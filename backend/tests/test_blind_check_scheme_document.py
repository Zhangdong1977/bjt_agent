"""上传要求文档解析（services/blind_check_scheme_doc、api/blind_check_scheme 的 parse-document，任务 10）。

纯单测：不连数据库 / Redis、不调模型（``KeyedGenerate`` 按块里的标记返回预设输出），目录用手拼的 schema
（见 blind_check_scheme_fixtures）。夹具现场生成：docx 用 python-docx、pdf 用 PyMuPDF、txt 直接写字节。
覆盖：三种格式抽文本、扫描件判定、编码识别、定位命中 / 未命中 / 多处、分块与合并去重、接口错误码、
临时文件被清理、不落库。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import fitz
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import deps
from backend.schemas.blind_check_scheme import SchemeDocumentParseResponse, UnparsedSentence
from backend.services import blind_check_scheme_doc as doc
from backend.services import blind_check_scheme_parse as parse
from backend.services.blind_check_scheme_doc import ChunkResult
from backend.services.blind_check_scheme_parse import SchemeParseResult
from backend.services.usage_context import get_usage_context
from backend.tests import blind_check_scheme_fixtures as fx

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 夹具：现场生成 docx / pdf / txt，假模型
# ---------------------------------------------------------------------------

_FILLER = [
    "投标人应当按照招标文件的要求编制投标文件。",
    "投标文件应当对招标文件提出的实质性要求和条件作出响应。",
    "本项目采用电子招标投标方式，投标人应当通过交易平台递交投标文件。",
]


def make_docx(path: Path, *, paragraphs: tuple[str, ...] = (), table: tuple[tuple[str, ...], ...] = ()) -> None:
    import docx

    document = docx.Document()
    for text in paragraphs:
        document.add_paragraph(text)
    if table:
        rows = document.add_table(rows=len(table), cols=len(table[0]))
        for row_index, row in enumerate(table):
            for column_index, text in enumerate(row):
                rows.cell(row_index, column_index).text = text
    document.save(str(path))


def make_pdf(path: Path, pages: list[list[str] | None]) -> None:
    """每一页是一行行文字；``None`` 表示这一页没有文字层（扫描页 / 图片页 / 空白页）。"""
    with fitz.open() as pdf:
        for lines in pages:
            page = pdf.new_page()
            for index, line in enumerate(lines or []):
                page.insert_text((72, 90 + 18 * index), line, fontname="china-s", fontsize=12)
        pdf.save(str(path))


def write_txt(path: Path, text: str, encoding: str) -> None:
    path.write_bytes(text.encode(encoding))


class KeyedGenerate:
    """假的模型调用：user 消息里含哪个标记，就返回哪个预设输出；记下每次收到的块。"""

    def __init__(self, outputs: dict[str, Any]):
        self.outputs = outputs
        self.calls: list[str] = []

    async def __call__(self, messages: list[dict[str, str]]) -> str:
        text = messages[1]["content"]
        self.calls.append(text)
        for marker, output in self.outputs.items():
            if marker in text:
                if isinstance(output, Exception):
                    raise output
                return json.dumps(output, ensure_ascii=False)
        raise AssertionError(f"假模型没有这一块的预设输出：{text[:80]!r}")


def text_document(lines: list[str], kind: str = "txt") -> doc.ExtractedDocument:
    """手拼的抽文本结果：每行一段（pdf 时每行一页）。"""
    units = [doc.Line(unit=index + 1, text=text) for index, text in enumerate(lines)]
    return doc.ExtractedDocument(kind=kind, unit_count=len(lines), lines=units, chars=sum(doc._text_chars(text) for text in lines))


# ---------------------------------------------------------------------------
# 抽文本
# ---------------------------------------------------------------------------


def test_extract_docx_reads_body_and_tables_in_document_order(tmp_path):
    path = tmp_path / "要求.docx"
    make_docx(
        path,
        paragraphs=("正文第一段", "", "正文第二段"),
        table=(("条款号", "条款名称", "编列内容"), ("10.1", "暗标编制要求", "正文采用宋体小四号字")),
    )

    document = doc.extract_docx(path)

    # 空段落不占号：正文、表格（逐行逐格）都按文档顺序排
    assert [(line.unit, line.text) for line in document.lines] == [
        (1, "正文第一段"),
        (2, "正文第二段"),
        (3, "条款号"),
        (4, "条款名称"),
        (5, "编列内容"),
        (6, "10.1"),
        (7, "暗标编制要求"),
        (8, "正文采用宋体小四号字"),
    ]
    assert (document.kind, document.unit_count) == ("docx", 8)
    assert document.chars == sum(doc._text_chars(line.text) for line in document.lines)
    assert document.text_box_paragraphs == 0 and document.pages_without_text is None
    # 表格单元格是「格子」：同格的段落同号，正文段落不在格里
    assert [line.container for line in document.lines] == [None, None, 0, 1, 2, 3, 4, 5]


def test_extract_docx_merged_cells_are_read_once(tmp_path):
    import docx

    path = tmp_path / "合并单元格.docx"
    document = docx.Document()
    table = document.add_table(rows=3, cols=2)
    for row in table.rows:
        for cell in row.cells:
            cell.text = ""
    table.cell(0, 0).merge(table.cell(0, 1)).text = "横向合并的一格"
    table.cell(1, 0).merge(table.cell(2, 0)).text = "纵向合并的一格"
    table.cell(1, 1).text = "普通格"
    table.cell(2, 1).text = "普通格二"
    document.save(str(path))

    extracted = doc.extract_docx(path)

    # 合并的格子在 XML 里只有一个：读一次，不按网格列数重复
    assert [line.text for line in extracted.lines] == ["横向合并的一格", "纵向合并的一格", "普通格", "普通格二"]


# VML 文本框（旧写法）：挂在段落的一个 run 上；%s 依次是命名空间声明、框里的文字
_VML_TEXT_BOX = (
    '<w:r %s><w:pict><v:shape id="tb1" style="width:200pt;height:50pt" xmlns:v="urn:schemas-microsoft-com:vml">'
    "<v:textbox><w:txbxContent><w:p><w:r><w:t>%s</w:t></w:r></w:p></w:txbxContent></v:textbox></v:shape></w:pict></w:r>"
)
# DrawingML 文本框：mc:Choice 与 mc:Fallback 各带一份内容，读取时只能取一份
_ALTERNATE_TEXT_BOX = (
    '<w:r xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    ' xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"'
    ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
    ' xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"'
    ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
    ' xmlns:v="urn:schemas-microsoft-com:vml"><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing><wp:inline>'
    '<a:graphic><a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"><wps:wsp><wps:txbx>'
    "<w:txbxContent><w:p><w:r><w:t>Choice 里的文字</w:t></w:r></w:p></w:txbxContent></wps:txbx></wps:wsp>"
    '</a:graphicData></a:graphic></wp:inline></w:drawing></mc:Choice><mc:Fallback><w:pict><v:shape id="tb2"><v:textbox>'
    "<w:txbxContent><w:p><w:r><w:t>Fallback 里的文字</w:t></w:r></w:p></w:txbxContent></v:textbox></v:shape></w:pict>"
    "</mc:Fallback></mc:AlternateContent></w:r>"
)


def test_extract_docx_reads_text_boxes_once_and_skips_the_fallback_copy(tmp_path):
    import docx
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls

    path = tmp_path / "文本框.docx"
    document = docx.Document()
    document.add_paragraph("封面上的项目名称")
    host = document.add_paragraph("前附表第 10.3 款")
    host._p.append(parse_xml(_VML_TEXT_BOX % (nsdecls("w"), "技术标（暗标）不得出现投标人名称。")))
    second = document.add_paragraph("第 10.4 款")
    second._p.append(parse_xml(_ALTERNATE_TEXT_BOX))
    document.add_paragraph("结尾段落")
    document.save(str(path))

    extracted = doc.extract_docx(path)

    # 文本框里的段落紧跟在它所在的段落后面；Fallback 那份重复的不取
    assert [line.text for line in extracted.lines] == [
        "封面上的项目名称",
        "前附表第 10.3 款",
        "技术标（暗标）不得出现投标人名称。",
        "第 10.4 款",
        "Choice 里的文字",
        "结尾段落",
    ]
    assert extracted.text_box_paragraphs == 2 and extracted.unit_count == 6


def test_extract_pdf_keeps_page_numbers_and_counts_pages_without_text(tmp_path):
    path = tmp_path / "要求.pdf"
    make_pdf(path, [["技术标（暗标）编制要求：", "正文采用宋体小四号字。"], None, ["页边距上下2.5cm。"], ["x"], []])

    document = doc.extract_pdf(path)

    assert (document.kind, document.unit_count) == ("pdf", 5)
    # 没有文字层的页（空白页、只有一个字符的页）不占行，其余的行带页码
    assert [(line.unit, line.text) for line in document.lines] == [
        (1, "技术标（暗标）编制要求："),
        (1, "正文采用宋体小四号字。"),
        (3, "页边距上下2.5cm。"),
    ]
    assert [line.container for line in document.lines] == [1, 1, 3]
    # 5 页里 3 页没有文字层：占到两成以上，标「疑似扫描件」（占到六成以上才在 extract_document 里拒绝）
    assert document.pages_without_text == 3 and document.likely_scanned is True
    assert document.unit_label(3) == "第 3 页" and document.region_label(3, 5) == "第 3～5 页"


@pytest.mark.parametrize(("blank_pages", "rejected", "suspect"), [(6, True, True), (3, False, True), (1, False, False)])
def test_scan_detection_follows_the_share_of_textless_pages(tmp_path, blank_pages, rejected, suspect):
    """没有文字层的页占到六成按扫描件拒绝；两成以上标「疑似扫描件」并在说明里提示；再少就当普通文件。"""
    path = tmp_path / "扫描件.pdf"
    make_pdf(path, [["正文采用宋体小四号字。"]] + [None] * blank_pages + [["页边距上下2.5cm。"]] * (9 - blank_pages))

    if rejected:
        with pytest.raises(doc.SchemeDocumentError) as caught:
            doc.extract_document(path, "pdf")
        assert (caught.value.kind, str(caught.value)) == ("scanned", doc.SCANNED_MESSAGE)
        return
    document = doc.extract_document(path, "pdf")
    assert document.likely_scanned is suspect and document.pages_without_text == blank_pages


def test_extract_pdf_rejects_encrypted_and_broken_files(tmp_path):
    path = tmp_path / "加密.pdf"
    make_pdf(path, [["正文采用宋体小四号字。"]])
    locked = tmp_path / "加密后.pdf"
    with fitz.open(str(path)) as pdf:
        pdf.save(str(locked), encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="owner-secret", user_pw="user-secret")
    with pytest.raises(doc.SchemeDocumentError) as caught:
        doc.extract_document(locked, "pdf")
    assert caught.value.kind == "encrypted" and "加密" in str(caught.value)

    (tmp_path / "坏的.pdf").write_bytes(b"%PDF-1.7\nnot really a pdf")
    with pytest.raises(doc.SchemeDocumentError) as caught:
        doc.extract_document(tmp_path / "坏的.pdf", "pdf")
    assert caught.value.kind == "unreadable"


@pytest.mark.parametrize(
    ("encoding", "expected_name"),
    [("utf-8", "utf-8"), ("utf-8-sig", "utf-8-sig"), ("gbk", "gb18030"), ("utf-16", "utf-16"), ("utf-16-le", "utf-16-le"), ("utf-16-be", "utf-16-be")],
)
def test_decode_txt_recognizes_common_chinese_encodings(encoding, expected_name):
    text = "技术标（暗标）编制要求：\n正文采用宋体小四号字，行距固定值25磅。\nA4 纸张 100 页\n"
    decoded, name = doc.decode_txt(text.encode(encoding))
    assert decoded == text and name == expected_name


def test_decode_txt_falls_back_leniently_and_extract_txt_rejects_binary_content(tmp_path):
    # 夹着坏字节的 utf-8：容错解码，不整份拒掉
    decoded, name = doc.decode_txt("正文采用宋体小四号字".encode("utf-8") + b"\xff\xfe" + "行距固定值25磅".encode("utf-8"))
    assert "宋体小四号字" in decoded and "行距固定值25磅" in decoded and name == "unknown"

    path = tmp_path / "要求.txt"
    write_txt(path, "正文采用宋体小四号字。\n\n   \n行距固定值25磅。", "gbk")
    document = doc.extract_document(path, "txt")
    # 空行、只有空白的行不占号
    assert [(line.unit, line.text) for line in document.lines] == [(1, "正文采用宋体小四号字。"), (2, "行距固定值25磅。")]
    assert (document.kind, document.unit_count) == ("txt", 2)

    for name, content in (("旧版.txt", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64), ("二进制.txt", b"abc\x00def\x00ghi")):
        (tmp_path / name).write_bytes(content)
        with pytest.raises(doc.SchemeDocumentError) as caught:
            doc.extract_document(tmp_path / name, "txt")
        assert caught.value.kind == "not_text" and "不是纯文本" in str(caught.value)


def test_extract_document_rejects_empty_broken_and_unsupported_inputs(tmp_path):
    path = tmp_path / "空的.docx"
    make_docx(path, paragraphs=("", "   "))
    with pytest.raises(doc.SchemeDocumentError) as caught:
        doc.extract_document(path, "docx")
    assert (caught.value.kind, str(caught.value)) == ("no_text", doc.NO_TEXT_MESSAGE)

    (tmp_path / "坏的.docx").write_bytes(b"PK\x03\x04not a zip")
    with pytest.raises(doc.SchemeDocumentError) as caught:
        doc.extract_document(tmp_path / "坏的.docx", "docx")
    assert caught.value.kind == "unreadable" and str(caught.value) == doc.UNREADABLE_MESSAGE

    with pytest.raises(doc.SchemeDocumentError) as caught:
        doc.extract_document(tmp_path / "坏的.docx", "doc")
    assert caught.value.kind == "unsupported"


# ---------------------------------------------------------------------------
# 定位
# ---------------------------------------------------------------------------


def test_locate_grows_from_the_anchor_along_format_keywords():
    lines = [*_FILLER, "暗标编制要求：", "正文采用宋体小四号字，行距固定值25磅。", "目录采用宋体四号字。", *_FILLER]

    regions = doc.locate(text_document(lines))

    assert len(regions) == 1
    region = regions[0]
    # 锚点前 3 行、锚点后顺着格式要求词（正文 / 宋体 / 行距 / 磅 / 目录……）生长，最后一个命中之后再留 3 行
    assert region.line_indexes == list(range(9))
    assert (region.anchors, region.weak, region.score) == (1, 7, 10)
    assert region.label(text_document(lines)) == "第 1～9 段" and region.lead_in is None


def test_locate_finds_nothing_without_blind_bid_words():
    # 只有格式要求、没有「暗标 / 盲评 / 匿名」这类词：不算找到（那些格式要求未必是给暗标部分的）
    assert doc.locate(text_document([*_FILLER, "正文采用宋体小四号字，行距固定值25磅。", "页边距上下2.5cm。"])) == []


@pytest.mark.parametrize("word", ["盲评", "盲审", "匿名评审", "隐藏投标人名称"])
def test_locate_accepts_other_names_of_blind_bidding_as_anchors(word):
    regions = doc.locate(text_document([*_FILLER, f"本项目技术标采用{word}，正文字体宋体小四号字。"]))
    assert len(regions) == 1 and regions[0].anchors == 1


def test_locate_ranks_regions_by_relevance():
    # 两处锚点隔着二十来行没有任何命中的行：不相接，各成一处
    lines = ["第八章 技术标格式（暗标）", "第九章 合同条款", *_FILLER * 7, "本项目技术标采用暗标评审。", "正文采用宋体小四号字，行距固定值25磅。", "页边距上下2.5cm，不得出现投标人名称。", *_FILLER]

    regions = doc.locate(text_document(lines))

    # 格式要求多的那处排前面
    assert [region.label(text_document(lines)) for region in regions] == ["第 21～29 段", "第 1～4 段"]
    assert (regions[0].score, regions[1].score) == (9, 3)
    assert [region.line_indexes for region in regions] == [list(range(20, 29)), list(range(4))]


def test_locate_keeps_nearby_mentions_in_one_region():
    """两个锚点隔着几行没有任何命中的行（没到 15 行 / 500 字的间隔上限）：连成一处。"""
    lines = ["第八章 技术标格式（暗标）", *_FILLER * 2, "本项目技术标采用暗标评审。", *_FILLER]

    regions = doc.locate(text_document(lines))

    assert len(regions) == 1 and regions[0].anchors == 2 and regions[0].line_indexes == list(range(11))


def test_locate_merges_overlapping_anchor_windows():
    lines = ["暗标评审说明", "正文字体宋体小四", "暗标编制要求", "页边距2.5厘米", *_FILLER]

    regions = doc.locate(text_document(lines))

    assert len(regions) == 1
    assert regions[0].anchors == 2 and regions[0].line_indexes == list(range(7))


def test_locate_carries_the_consequence_lead_in_above_a_list():
    lead_in = "投标人或其投标文件有下列情形之一的，其投标作否决投标处理："
    entries = ["B1.1 有串通投标的；", "B1.2 不按评标委员会要求澄清的；", "B1.3 投标报价低于成本的；", "B1.4 未按要求提交保证金的；", "B1.5 投标文件未经签字盖章的；"]
    lines = ["附件B 否决投标条件", lead_in, *entries, "B1.6 投标文件技术暗标部分出现投标人名称的。", "B1.7 有其他违法行为的；"]

    regions = doc.locate(text_document(lines))

    region = regions[0]
    # 引导句隔着 5 条列举条目在锚点上方：跟着这一处走（模型据以定级），区间的标签仍是主体的范围
    assert region.lead_in == 1 and region.line_indexes == [1, *range(4, 9)]
    assert region.label(text_document(lines)) == "第 5～9 段"

    # 引导句里没写后果的（「包括以下内容：」）不算
    without_consequence = ["包括以下内容：", *entries, "B1.6 投标文件技术暗标部分出现投标人名称的。"]
    assert doc.locate(text_document(without_consequence))[0].lead_in is None


def test_locate_expands_back_to_the_start_of_the_table_cell():
    lines = ["投标人须知前附表", "1、标题采用宋体四号字", "2、A4 纸张", "3、页边距2.5厘米", "4、目录标题黑体", "5、行距固定值28磅", "6、技术部分（暗标）", "7、不得出现投标人名称"]
    document = text_document(lines)
    # 第 2～8 段在前附表的同一个单元格里
    for line in document.lines[1:]:
        line.container = 0

    region = doc.locate(document)[0]

    # 锚点在第 7 段：往前不止 3 行，一直带到这一格的开头（第 2 段），格里的要求一条不落
    assert region.start == 1 and region.line_indexes == list(range(1, 8))
    assert region.label(document) == "第 2～8 段"


def test_locate_labels_pages_for_pdfs():
    lines = ["第一章 招标公告", "技术部分（暗标）编制要求", "正文宋体小四号字", "第二章 评标办法"]

    region = doc.locate(text_document(lines, kind="pdf"))[0]

    # 锚点页前带 1 页、后顺着命中生长，最后再留到 3 行（页）上下文
    assert region.label(text_document(lines, kind="pdf")) == "第 1～4 页"


# ---------------------------------------------------------------------------
# 分块
# ---------------------------------------------------------------------------


def _chunk(order: int, relevance: int) -> doc.Chunk:
    return doc.Chunk(region=order, order=order, line_indexes=[order], text=str(order), chars=1, relevance=relevance)


def test_build_chunks_cuts_at_line_boundaries_and_keeps_a_colon_lead_in_with_its_list():
    lines = ["暗标说明。", "有下列情形之一的，其投标作否决投标处理：", "1.未按暗标要求编制的。"]
    document = text_document(lines)
    regions = doc.locate(document)

    chunks = doc.build_chunks(document, regions, chunk_chars=34)

    # 以冒号结尾的引导句不收尾：挪到下一块，和它的条目在一起
    assert [chunk.line_indexes for chunk in chunks] == [[0], [1, 2]]
    assert [chunk.order for chunk in chunks] == [0, 1]
    assert chunks[1].text == "\n".join(lines[1:])
    # 引导句自己就超限、单独成块时不挪
    assert [chunk.line_indexes for chunk in doc.build_chunks(document, regions, chunk_chars=10)] == [[0], [1], [2]]


def test_build_chunks_numbers_chunks_in_document_order():
    lines = ["暗标评审说明"] + [f"{number}、正文采用宋体小四号字，行距固定值25磅。" for number in range(1, 13)]
    document = text_document(lines)
    chunks = doc.build_chunks(document, doc.locate(document), chunk_chars=60)

    assert [chunk.order for chunk in chunks] == list(range(len(chunks))) and len(chunks) >= 3
    # 块首尾相接、不重不漏，每块（单独一行就超限的除外）不超上限
    located = [index for region in doc.locate(document) for index in region.line_indexes]
    assert [index for chunk in chunks for index in chunk.line_indexes] == located
    assert all(chunk.chars <= 60 or len(chunk.line_indexes) == 1 for chunk in chunks)


def test_pick_chunks_keeps_the_most_relevant_chunks_in_document_order():
    chunks = [_chunk(order, score) for order, score in enumerate([5, 50, 9, 50, 1, 7, 3, 8, 2, 4])]

    kept, dropped = doc.pick_chunks(chunks, 3)

    assert [chunk.order for chunk in kept] == [1, 2, 3]
    assert [chunk.order for chunk in dropped] == [0, 4, 5, 6, 7, 8, 9]
    assert doc.pick_chunks(chunks[:3], 3) == (chunks[:3], [])


# ---------------------------------------------------------------------------
# 合并：出处换回原文位置、同一检测项去重、未解析去重、说明按块归类
# ---------------------------------------------------------------------------


def _item(**overrides):
    item = {"group": "正文", "item": "正文字体", "raw": "宋体", "quote": "正文采用宋体小四号字", "where": None, "note": None}
    item.update(overrides)
    return item


def _outcome(document, order, text, output, *, start=1, word="段") -> ChunkResult:
    """把一段文字当成一块（第 ``start`` 段 / 页起）按任务 05 的核对逻辑整理出来的结果。"""
    units = range(start, start + len(text.split("\n")))
    chunk = doc.Chunk(region=order, order=order, line_indexes=[unit - 1 for unit in units], text=text, chars=doc._text_chars(text), relevance=1)
    return ChunkResult(chunk=chunk, result=parse.assemble_result(text, output, fx.synthetic_catalog()), line_labels=[f"第 {unit} {word}" for unit in units])


def _merge(document, *outcomes, extra_notes=None):
    return doc.merge_chunk_results(document, list(outcomes), fx.synthetic_catalog(), extra_notes=extra_notes)


@pytest.mark.parametrize(("word", "first", "second"), [("段", "第 57 段（1）", "第 58 段（2）"), ("页", "第 12 页（1）", "第 13 页（2）")])
def test_merge_rewrites_chunk_positions_into_document_ones_and_marks_the_source_as_upload(word, first, second):
    document = text_document(["占位"] * 300)
    text = "（1）正文采用宋体小四号字\n（2）页边距上下2.5cm\n违反上述要求的，否决其投标。"
    outcome = _outcome(
        document,
        0,
        text,
        fx.model_output(
            items=[
                _item(where="（1）"),
                {"group": "页面设置", "item": "页上边距", "raw": "2.5厘米", "quote": "页边距上下2.5cm", "where": "（2）", "note": None},
            ]
        ),
        start=57 if word == "段" else 12,
        word=word,
    )
    # 合并之前是块内的位置（「第 1 段」）与粘贴来源
    before = next(item for item in outcome.result.items if item.label == "正文字体")
    assert (before.source.where, before.source.kind) == ("第 1 段（1）", "paste")

    result = _merge(document, outcome)

    font, margin = result.items[1], result.items[0]
    assert (font.source.kind, font.source.where, font.source.quote) == ("upload", first, "正文采用宋体小四号字")
    # 出处里没有等级依据；检查项不分等级，一律按废标项计
    assert (margin.source.where, margin.level, margin.level_source) == (second, "fatal", "scheme") and "level_basis" not in margin.source.model_dump()


def test_merge_joins_the_same_requirement_found_in_several_chunks_and_keeps_the_first_location():
    document = text_document(["占位"] * 300)
    plain = _outcome(document, 0, "暗标编制要求\n正文字体宋体", {"items": [_item(quote="正文字体宋体")], "unparsed": []}, start=10)
    later = _outcome(
        document, 1, "技术标（暗标）排版\n正文字体宋体\n未按要求编制的，作否决投标处理",
        {"items": [_item(quote="正文字体宋体")], "unparsed": []}, start=200,
    )

    result = _merge(document, plain, later)

    # 取值相同：并成一条，出处留在文档里先出现的那一处，并提示原文多处提出；检查项不分等级，不从后果句定级
    assert [(item.label, item.raw) for item in result.items] == [("正文字体", "宋体")]
    item = result.items[0]
    assert (item.level, item.level_source, item.source.where) == ("fatal", "scheme", "第 11 段")
    assert item.warnings == ["原文多处对本项提出同一要求（第 11 段、第 201 段）"]
    assert result.unparsed == [] and result.notes == []
    # 处理顺序反过来（相关度高的块先返回）结果不变：按文档位置定先后
    assert [item.warnings for item in _merge(document, later, plain).items] == [item.warnings]


def test_merge_keeps_the_first_requirement_on_conflict_and_reports_the_other():
    document = text_document(["占位"] * 300)
    later = _outcome(document, 1, "技术标（暗标）排版\n正文字体宋体", {"items": [_item(quote="正文字体宋体")], "unparsed": []}, start=200)
    earlier = _outcome(document, 0, "暗标编制要求\n正文字体仿宋", {"items": [_item(raw="仿宋", quote="正文字体仿宋")], "unparsed": []}, start=10)

    result = _merge(document, later, earlier)

    # 文档里先出现的一处留下，后一处的原句进「未解析」、说明里记一笔
    assert [(item.raw, item.source.where) for item in result.items] == [("仿宋", "第 11 段")]
    assert [(sentence.text, sentence.where) for sentence in result.unparsed] == [("正文字体宋体", "第 201 段")]
    assert "检测项「正文字体」已有一条要求「仿宋」（第 11 段），这一处的「宋体」没有并入，请人工确认" in result.unparsed[0].reason
    assert result.notes == ["有 1 个检测项在文档多处提出了不同的要求：保留了先出现的一处，另一处的原句列在「未解析」里，请人工确认"]


def test_merge_dedupes_unparsed_sentences_and_merges_their_reasons():
    document = text_document(["占位"] * 300)
    first = _outcome(document, 0, "暗标编制要求\n商务标与技术标分别独立成册", {"items": [], "unparsed": [{"text": "商务标与技术标分别独立成册", "reason": "原因甲"}]}, start=10)
    second = _outcome(document, 1, "技术标（暗标）说明\n商务标与技术标分别独立成册", {"items": [], "unparsed": [{"text": "商务标与技术标分别独立成册", "reason": parse.UNCOVERED_REASON}]}, start=200)

    result = _merge(document, first, second)

    # 同一句只列一次，位置取先出现的；查漏的套话让位于具体理由
    assert [(sentence.text, sentence.reason, sentence.where) for sentence in result.unparsed] == [("商务标与技术标分别独立成册", "原因甲", "第 11 段")]
    # 两块都没有检查项：不算「一处都没识别出」（有未解析的原句）
    assert result.notes == []


def test_a_sentence_listed_several_times_all_with_the_boilerplate_keeps_a_reason():
    """同一句原文出现在好几处、每处都没被识别：合并「未解析」时几次的理由都是查漏套话，套话要留着，\n    不能并成空理由（任务 10 真实文件实测：青海一份要求里「字体颜色为黑色」在三段里各出现一次，理由成了空串）。"""
    # 任务 05 单块内的整理：两段里有同一句像格式要求的话，模型一条都没提
    text = "暗标编制要求：\n字体颜色为黑色，无下划线。\n注意事项：字体颜色为黑色，无下划线。"
    single = asyncio.run(parse.parse_requirement(text, generate=KeyedGenerate({"暗标": {"items": [], "unparsed": []}}), catalog=fx.synthetic_catalog()))
    assert single.unparsed, "查漏应当把这两段列进未解析"
    assert all(sentence.reason for sentence in single.unparsed), [sentence.reason for sentence in single.unparsed]

    # 任务 10 的跨块合并：两块各自把同一句列为未解析，理由都是套话
    document = text_document(["占位"] * 300)
    output = {"items": [], "unparsed": [{"text": "字体颜色为黑色", "reason": parse.UNCOVERED_REASON}]}
    first = _outcome(document, 0, "技术标（暗标）一\n字体颜色为黑色", output, start=10)
    second = _outcome(document, 1, "技术标（暗标）二\n字体颜色为黑色", output, start=200)

    result = _merge(document, first, second)

    assert [(sentence.text, sentence.reason, sentence.where) for sentence in result.unparsed] == [
        ("字体颜色为黑色", parse.UNCOVERED_REASON, "第 11 段")
    ]


def test_merge_prefixes_chunk_notes_with_their_location_and_drops_boilerplate():
    document = text_document(["占位"] * 300)
    text = "暗标编制要求\n正文采用宋体小四号字\n页码居中，字体颜色为黑色"
    quiet = _outcome(document, 0, "技术标（暗标）评审方式\n评委个人评审", {"items": [], "unparsed": []}, start=5)
    talky = _outcome(document, 1, text, {"items": [_item()], "unparsed": []}, start=10)
    assert talky.result.notes and "没被识别成检查项" in talky.result.notes[0]

    result = _merge(document, quiet, talky)

    # 什么都没识别出的块不带任务 05 那句「请确认粘贴的是…」；其余的说明前面标出这一块在原文里的位置
    assert result.notes == ["【第 10～12 段】另有 1 句像是格式要求但没被识别成检查项，已列在「未解析」里，请确认"]


def test_merge_says_so_when_every_chunk_came_back_empty():
    document = text_document(["占位"] * 300)
    outcomes = [_outcome(document, order, "技术标（暗标）评审方式", {"items": [], "unparsed": []}, start=10 * (order + 1)) for order in range(3)]

    result = _merge(document, *outcomes, extra_notes=["另附的一条说明"])

    assert result.items == [] and result.unparsed == []
    assert result.notes == ["定位到的 3 处内容里没有识别出对投标文件（暗标部分）的格式要求；请核对，或把要求文字直接粘贴进来", "另附的一条说明"]


def test_requirement_text_is_capped_at_the_limit_on_line_boundaries(monkeypatch):
    monkeypatch.setattr(doc, "REQUIREMENT_TEXT_MAX_LENGTH", 25)
    document = text_document(["0123456789", "一二三四五六七八九", "abcdefghij", "十一二三四五"])

    text, cut = doc._requirement_text(document, [doc.build_chunks(document, [doc.Region(start=0, end=2)])[0], doc.build_chunks(document, [doc.Region(start=2, end=4)])[0]])

    # 整行地截到上限内；没存进去的块的位置带回来
    assert text == "0123456789\n一二三四五六七八九" and cut == "第 3～4 段"
    assert doc._requirement_text(document, [doc.build_chunks(document, [doc.Region(start=0, end=2)])[0]]) == ("0123456789\n一二三四五六七八九", None)


# ---------------------------------------------------------------------------
# 逐块调模型
# ---------------------------------------------------------------------------


def _small_chunks(document: doc.ExtractedDocument) -> list[doc.Chunk]:
    return doc.build_chunks(document, doc.locate(document), 12)


def test_parse_chunks_calls_the_model_once_per_chunk_and_maps_lines_to_the_document():
    document = text_document(["暗标编制要求", "正文采用宋体小四号字", "页边距上下2.5cm"])
    generate = KeyedGenerate({"暗标编制要求": {"items": [], "unparsed": []}, "宋体": {"items": [_item(quote="正文采用宋体小四号字")], "unparsed": []}, "页边距": {"items": [], "unparsed": [{"text": "页边距上下2.5cm", "reason": "原因"}]}})

    outcomes = asyncio.run(doc.parse_chunks(document, _small_chunks(document), generate=generate, catalog=fx.synthetic_catalog()))

    # 三块各调一次；每块知道自己的「第几行」在原文的哪一段
    assert sorted(generate.calls) == ["暗标编制要求", "正文采用宋体小四号字", "页边距上下2.5cm"]
    assert [(outcome.chunk.order, outcome.line_labels) for outcome in outcomes] == [(0, ["第 1 段"]), (1, ["第 2 段"]), (2, ["第 3 段"])]
    assert outcomes[1].result.items[0].source.where == "第 1 段"  # 块内的位置，合并时才换回原文位置


def test_parse_chunks_fails_as_a_whole_when_a_chunk_fails():
    document = text_document(["暗标编制要求", "正文采用宋体小四号字", "页边距上下2.5cm"])
    generate = KeyedGenerate({"宋体": parse.SchemeParseError("AI 解析超时，请稍后重试", kind="timeout"), "页边距": {"items": [], "unparsed": []}, "暗标编制要求": {"items": [], "unparsed": []}})

    # 抛出来的是任务 05 的那个错误本身（不是 ExceptionGroup），接口层照粘贴解析那样映射状态码
    with pytest.raises(parse.SchemeParseError) as caught:
        asyncio.run(doc.parse_chunks(document, _small_chunks(document), generate=generate, catalog=fx.synthetic_catalog()))
    assert (caught.value.kind, str(caught.value)) == ("timeout", "AI 解析超时，请稍后重试")


# ---------------------------------------------------------------------------
# 组合入口
# ---------------------------------------------------------------------------


def _parse(path: Path, generate: KeyedGenerate) -> SchemeDocumentParseResponse:
    return asyncio.run(doc.parse_requirement_document(path, kind=path.suffix.lower().lstrip("."), filename=path.name, generate=generate, catalog=fx.synthetic_catalog()))


def test_document_without_blind_bid_words_is_reported_as_not_found_without_calling_the_model(tmp_path):
    path = tmp_path / "无暗标条款.docx"
    make_docx(path, paragraphs=("第一章 招标公告", *_FILLER, "投标文件正文字体采用宋体小四号字。"))
    generate = KeyedGenerate({})

    response = _parse(path, generate)

    assert response.document.located is False and response.document.regions == []
    assert (response.items, response.unparsed, response.requirement_text) == ([], [], "")
    assert response.notes == [doc.NOT_FOUND_NOTE] and generate.calls == []
    info = response.document
    assert (info.filename, info.kind, info.paragraphs, info.pages) == (path.name, "docx", 5, None)
    assert info.chars == sum(doc._text_chars(line.text) for line in doc.extract_docx(path).lines)
    assert (info.truncated, info.likely_scanned) == (False, False)


def test_regions_that_only_mention_blind_bidding_are_not_sent_to_the_model(tmp_path):
    path = tmp_path / "目录.txt"
    write_txt(path, "第八章 投标文件格式\n技术标（暗标）\n商务标（明标）\n第九章 合同条款", "utf-8")
    generate = KeyedGenerate({})

    response = _parse(path, generate)

    # 找到了提到「暗标」的地方，但旁边没有任何格式要求词（目录条目）：不调模型，说明里讲清楚
    assert response.document.located is True and response.document.regions[0].parsed is False
    assert (response.items, response.unparsed) == ([], [])
    assert generate.calls == []
    assert response.notes == ["文档里有 1 处提到「暗标」，但旁边没有字体、字号、行距、页边距这类格式要求，没有解析；如果要求写在别处，请把那一段文字粘贴进来"]


def test_parse_requirement_document_end_to_end_on_a_docx(tmp_path):
    path = tmp_path / "招标文件.docx"
    make_docx(
        path,
        paragraphs=("第一章 招标公告", *_FILLER),
        table=(
            ("条款号", "条款名称", "编列内容"),
            ("10.1", "暗标编制要求", "正文采用宋体小四号字"),
            ("10.2", "暗标排版要求", "页边距上下2.5cm，不得出现投标人名称"),
        ),
    )
    generate = KeyedGenerate(
        {
            "正文采用宋体小四号字": fx.model_output(
                items=[
                    _item(where="10.1"),
                    {"group": "页面设置", "item": "页上边距", "raw": "2.5厘米", "quote": "页边距上下2.5cm", "where": "10.2", "note": None},
                    {"group": "内容检查", "item": "不允许出现投标人名称", "raw": "是", "quote": "不得出现投标人名称", "where": "10.2", "note": None},
                ],
                unparsed=[{"text": "暗标编制要求", "reason": "目录里没有对应的检测项"}],
            )
        }
    )

    response = _parse(path, generate)

    # 两行相邻的暗标条款连成一处、一块，只调一次模型
    assert len(generate.calls) == 1
    info = response.document
    assert (info.kind, info.located, info.truncated, info.paragraphs) == ("docx", True, False, 13)
    assert [(region.label, region.parsed) for region in info.regions] == [("第 6～13 段", True)]
    assert [item.label for item in response.items] == ["页上边距", "正文字体", "不允许出现投标人名称"]
    # 出处：上传来源；位置是原文的段号（条款编号写在上一个单元格里、这一段里找不到，就不带）
    assert all(item.source.kind == "upload" for item in response.items)
    assert [item.source.where for item in response.items] == ["第 13 段", "第 10 段", "第 13 段"]
    assert [sentence.where for sentence in response.unparsed] == ["第 9 段"]
    # 定位到的原文按文档顺序带回（发起检查时存进方案快照）
    lines = doc.extract_docx(path).lines
    assert response.requirement_text == "\n".join(line.text for line in lines[5:13])


def test_document_with_too_many_regions_keeps_the_most_relevant_and_flags_truncation(tmp_path, monkeypatch):
    monkeypatch.setattr(doc, "MAX_CHUNKS", 2)
    rich = ["暗标编制要求", "正文采用宋体小四号字，行距固定值25磅。", "页边距上下2.5cm。", "不得出现投标人名称。"]
    plain = ["本项目技术标采用暗标评审。", "技术标篇幅不得超过200页。"]
    # 四处各不相连（中间隔着 18 行没有任何命中的行），第二处格式要求最多
    lines: list[str] = []
    for cluster in (plain, rich, plain, plain):
        lines.extend([*cluster, *_FILLER * 6])
    path = tmp_path / "多处提到.txt"
    write_txt(path, "\n".join(lines), "utf-8")
    generate = KeyedGenerate({"宋体": {"items": [_item(quote="正文采用宋体小四号字")], "unparsed": []}, "200页": {"items": [], "unparsed": []}})

    response = _parse(path, generate)

    document = doc.extract_document(path, "txt")
    located = doc.locate(document)
    labels = [region.label(document) for region in located]
    assert len(labels) == 4 and located[0].score > located[1].score == located[2].score == located[3].score
    # 只解析相关度最高的两块（第二处 + 文档里最靠前的那处），其余标出没解析；整体标截断
    assert [(region.label, region.parsed) for region in response.document.regions] == [(label, index < 2) for index, label in enumerate(labels)]
    assert response.document.truncated is True and len(generate.calls) == 2
    assert response.notes[-1] == f"文档里定位到的暗标相关内容较多，只解析了相关度最高的 2 块；这几处没有解析：{labels[2]}、{labels[3]}"


def test_pdf_with_textless_pages_is_parsed_and_reports_what_could_not_be_read(tmp_path):
    path = tmp_path / "要求.pdf"
    make_pdf(path, [None, ["技术标（暗标）编制要求：", "正文采用宋体小四号字。"], None, ["页边距上下2.5cm。"], ["第三章 评标办法（综合评估法）"]])
    generate = KeyedGenerate({"宋体": {"items": [_item(quote="正文采用宋体小四号字")], "unparsed": []}})

    response = _parse(path, generate)

    info = response.document
    # 5 页里 2 页没有文字层：占到两成、不到六成——照常解析，标「疑似扫描件」并在说明里提示
    assert (info.kind, info.pages, info.paragraphs, info.pages_without_text, info.likely_scanned) == ("pdf", 5, None, 2, True)
    assert info.located is True and info.regions[0].label == "第 2～5 页"
    assert [item.source.where for item in response.items] == ["第 2 页"]
    assert response.notes[-1] == "文档有 2 页没有文字层（扫描页、图片页或空白页），这些页里的要求读不到；如果要求在其中，请把文字粘贴进来"


# ---------------------------------------------------------------------------
# 接口函数：POST /api/blind-check/scheme/parse-document
# ---------------------------------------------------------------------------

URL = "/api/blind-check/scheme/parse-document"
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class _User:
    id = "user-1"
    username = "张三"
    external_user_id = 42
    enterprise_name = "某公司"
    interior_user = False


class _SpySession:
    """假的数据库会话：谁来要会话、往里加东西，都记下来。"""

    def __init__(self) -> None:
        self.requests = 0
        self.added: list = []


class RecordingGenerate:
    """假的模型调用：记下调用时的用量归属与临时目录里有什么，再返回预设输出。"""

    def __init__(self, folder: Path, content: Any):
        self.folder, self.content, self.seen = folder, content, []

    async def __call__(self, messages: list[dict[str, str]]) -> str:
        context = get_usage_context()
        self.seen.append(
            {
                "user": (context.local_user_id, context.external_user_id, context.task_id) if context else None,
                "files": sorted(path.name for path in self.folder.iterdir()),
                "text": messages[1]["content"],
            }
        )
        if isinstance(self.content, Exception):
            raise self.content
        return json.dumps(self.content, ensure_ascii=False)


@pytest.fixture
def api(monkeypatch, tmp_path):
    """挂在 /api 下的方案接口 + 假登录用户；上传件的临时目录指到 tmp_path，便于核对用完即删。"""
    from backend.api import blind_check_scheme as route

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(route, "load_catalog", lambda: fx.synthetic_catalog())
    spy = _SpySession()

    def session():
        spy.requests += 1
        return spy

    app = FastAPI()
    app.include_router(route.router, prefix="/api")
    app.dependency_overrides[deps.get_db_session] = session

    def build(*, logged_in: bool = True, generate: Any = None) -> TestClient:
        if logged_in:
            app.dependency_overrides[deps.get_current_active_user] = lambda: _User()
        if generate is not None:
            monkeypatch.setattr(route, "call_parse_model", generate)
        return TestClient(app)

    return SimpleNamespace(build=build, route=route, spy=spy, tmp=tmp_path)


def _upload(client: TestClient, filename: str, content: bytes, mime: str = "application/octet-stream"):
    return client.post(URL, files={"file": (filename, content, mime)})


def _leftovers(api) -> list[str]:
    """临时目录里还留着多少个本接口落的上传件。"""
    return sorted(path.name for path in api.tmp.glob("bjt-scheme-doc-*"))


def test_route_rejects_unsupported_types_with_415(api):
    client = api.build(generate=RecordingGenerate(api.tmp, fx.model_output()))
    for filename, content, detail in (
        ("旧版.doc", OLE_MAGIC + b"\x00" * 64, "暂不支持 .doc（Word 97-2003 旧版格式），请用 Word 打开后另存为 .docx 再上传"),
        ("要求.exe", b"MZ\x90\x00" + b"\x00" * 16, "暂不支持 exe 格式，请上传 DOCX、PDF 或 TXT 文件"),
        ("没有扩展名", b"plain text", "暂不支持 未知 格式，请上传 DOCX、PDF 或 TXT 文件"),
    ):
        response = _upload(client, filename, content)
        assert (response.status_code, response.json()["detail"]) == (415, detail), filename
    # 没落到临时目录、没碰数据库
    assert _leftovers(api) == [] and api.spy.requests == 0


def test_route_rejects_oversized_files_with_413(api, monkeypatch):
    assert api.route.SCHEME_DOC_MAX_BYTES == 30 * 1024 * 1024  # 本接口自己的大小上限：30 MB（说明在接口文件里）
    monkeypatch.setattr(api.route, "SCHEME_DOC_MAX_BYTES", 1024 * 1024)

    response = _upload(api.build(), "要求.txt", b"x" * (1024 * 1024 + 1))

    assert (response.status_code, response.json()["detail"]) == (413, "文件过大（1.0 MB），上传要求文档最大支持 1 MB")
    assert _leftovers(api) == []


def test_route_keeps_the_shared_upload_checks(api):
    client = api.build()
    empty = _upload(client, "空.txt", b"")
    assert (empty.status_code, empty.json()["detail"]) == (400, "文件内容为空，请重新选择文件")
    # 扩展名是 .docx、文件头却是旧版 .doc：沿用草稿上传的判型与文案
    fake = _upload(client, "假货.docx", OLE_MAGIC + b"\x00" * 64)
    assert fake.status_code == 400 and "文件实为旧版 .doc（Word 97-2003）" in fake.json()["detail"]
    assert _leftovers(api) == []


def test_route_returns_readable_422_for_documents_it_cannot_read(api, tmp_path):
    generate = RecordingGenerate(api.tmp, fx.model_output())
    client = api.build(generate=generate)
    samples = tmp_path / "samples"  # 夹具不放临时目录本身
    samples.mkdir()
    scanned = samples / "扫描件.pdf"
    make_pdf(scanned, [["正文采用宋体小四号字。"]] + [None] * 9)
    broken = samples / "坏的.docx"
    broken.write_bytes(b"PK\x03\x04not a zip")
    blank = samples / "没字.docx"
    make_docx(blank, paragraphs=(" ", ""))

    for path, message in ((scanned, doc.SCANNED_MESSAGE), (broken, doc.UNREADABLE_MESSAGE), (blank, doc.NO_TEXT_MESSAGE)):
        response = _upload(client, path.name, path.read_bytes())
        assert (response.status_code, response.json()["detail"]) == (422, message), path.name
    # 读不了就不调模型；临时文件都删了
    assert generate.seen == [] and _leftovers(api) == []


def test_route_requires_login(api):
    response = _upload(api.build(logged_in=False), "要求.txt", "正文采用宋体小四号字".encode())
    assert response.status_code == 401
    assert _leftovers(api) == []


def test_route_reports_a_document_without_blind_bid_requirements(api):
    generate = RecordingGenerate(api.tmp, fx.model_output())
    client = api.build(generate=generate)
    text = "投标文件应当对招标文件提出的实质性要求和条件作出响应。\n本项目采用电子招标投标方式。"

    response = _upload(client, "须知.txt", text.encode("utf-8"))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["items"] == [] and body["unparsed"] == [] and body["requirement_text"] == ""
    assert body["notes"] == [doc.NOT_FOUND_NOTE]
    assert body["document"] == {
        "filename": "须知.txt", "kind": "txt", "pages": None, "paragraphs": 2, "chars": doc._text_chars(text),
        "likely_scanned": False, "pages_without_text": None, "text_box_paragraphs": None,
        "located": False, "regions": [], "truncated": False,
    }
    # 没定位到就不调模型
    assert generate.seen == [] and _leftovers(api) == []


def test_route_parses_an_uploaded_document_and_cleans_up_after_itself(api):
    generate = RecordingGenerate(api.tmp, fx.model_output())
    client = api.build(generate=generate)
    # gbk 编码的 txt：粘贴解析那条测试用的同一段要求原文，前面加一行带「暗标」的标题
    text = "暗标编制要求：\n" + fx.REQUIREMENT_TEXT

    response = _upload(client, "要求.txt", text.encode("gbk"), "text/plain")

    assert response.status_code == 200, response.text
    body = response.json()
    # 检查项进的是与粘贴解析同一张列表：出处是上传来源，位置是原文的段号
    assert [(item["label"], item["source"]["kind"], item["source"]["where"]) for item in body["items"]] == [
        ("页上边距", "upload", "第 3 段（2）"), ("页下边距", "upload", "第 3 段（2）"), ("正文字体", "upload", "第 2 段（1）"),
        ("正文字号", "upload", "第 2 段（1）"), ("行距", "upload", "第 2 段（1）"), ("不允许出现投标人名称", "upload", "第 3 段（2）"),
    ]
    assert [(sentence["text"], sentence["where"]) for sentence in body["unparsed"]] == [("商务标与技术标分别独立成册", "第 4 段")]
    relevance = doc.locate(text_document(text.split("\n")))[0].score
    assert body["document"] == {
        "filename": "要求.txt", "kind": "txt", "pages": None, "paragraphs": 5, "chars": doc._text_chars(text),
        "likely_scanned": False, "pages_without_text": None, "text_box_paragraphs": None, "located": True,
        "regions": [{"label": "第 1～5 段", "chars": doc._text_chars(text), "relevance": relevance, "parsed": True}],
        "truncated": False,
    }
    assert body["requirement_text"] == text
    # 调模型的那一会儿：上传件落在临时目录里、用量按登录用户记（任务号为空）；返回之后文件删掉
    assert len(generate.seen) == 1
    assert generate.seen[0]["user"] == ("user-1", 42, None)
    assert len(generate.seen[0]["files"]) == 1 and generate.seen[0]["files"][0].startswith("bjt-scheme-doc-")
    assert generate.seen[0]["text"] == text
    assert _leftovers(api) == []
    # 全程没有人来要数据库会话，也没有东西被 add 进去（不落库、不建 documents 行）
    assert api.spy.requests == 0 and api.spy.added == []


@pytest.mark.parametrize(("kind", "status_code"), [("timeout", 504), ("busy", 503), ("bad_output", 502), ("failed", 502), ("something-new", 502)])
def test_route_maps_model_failures_like_the_paste_parse(api, kind, status_code):
    generate = RecordingGenerate(api.tmp, parse.SchemeParseError("给用户看的一句话", kind=kind))

    response = _upload(api.build(generate=generate), "要求.txt", ("暗标编制要求：\n" + fx.REQUIREMENT_TEXT).encode("utf-8"))

    assert (response.status_code, response.json()["detail"]) == (status_code, "给用户看的一句话")
    # 出错时临时文件照样删
    assert _leftovers(api) == []


def test_route_returns_readable_503_when_the_catalog_cannot_be_read(api, monkeypatch):
    def broken():
        raise FileNotFoundError("schema.json")

    monkeypatch.setattr(api.route, "load_catalog", broken)
    response = _upload(api.build(), "要求.txt", ("暗标编制要求：\n" + fx.REQUIREMENT_TEXT).encode("utf-8"))
    assert (response.status_code, response.json()["detail"]) == (503, "检测项目录暂时不可用，请稍后重试")
    assert _leftovers(api) == []


def test_route_is_not_billed_and_has_no_database_dependency(api):
    source = Path(api.route.__file__).read_text(encoding="utf-8")
    for forbidden in ("authorize_billable_task_start", "billing", "task_lifecycle", "BlindCheckTask("):
        assert forbidden not in source, forbidden
    assert "db" not in inspect.signature(api.route.parse_scheme_document).parameters
    # 服务模块只读文件、调模型：不 import ORM、不派发解析任务、不做 OCR，也没有哪个函数带数据库会话参数
    service = Path(doc.__file__).read_text(encoding="utf-8")
    for forbidden in ("from backend.models", "import Document", ".delay(", "celery", "ocr"):
        assert forbidden not in service, forbidden
    assert [name for name, member in inspect.getmembers(doc, inspect.isfunction) if "db" in inspect.signature(member).parameters] == []


# ---------------------------------------------------------------------------
# 第二轮补的（2026-12-17 下午）：文件头按类型核、乱码 txt、超时与不卡事件循环
# ---------------------------------------------------------------------------

_TRADITIONAL = "投標文件應按照招標文件的要求編製，技術標採用暗標方式評審，不得出現投標人名稱、地址、徽標及可識別身分的文字。" * 5


def test_txt_that_decodes_into_garbage_is_rejected_instead_of_reported_as_not_found(tmp_path):
    path = tmp_path / "繁體.txt"
    # 繁体存成 Big5：按 GBK 也「解得开」，但解出来是乱码——拒绝并说清原因，不能报成「未找到暗标要求」
    write_txt(path, _TRADITIONAL, "big5")
    with pytest.raises(doc.SchemeDocumentError) as caught:
        doc.extract_document(path, "txt")
    assert (caught.value.kind, str(caught.value)) == ("garbled", doc.GARBLE_MESSAGE)

    # 繁体存成 UTF-8 / GBK 是正常文字（繁体字不在一级字库里，也不能当成乱码）：照常读出来
    # （定位用的词表是简体的，繁体文件定位不到、报「未找到暗标要求」——已知限制，不在本测试范围）
    for encoding in ("utf-8", "gbk"):
        write_txt(path, _TRADITIONAL, encoding)
        document = doc.extract_document(path, "txt")
        assert document.lines[0].text == _TRADITIONAL and document.unit_count == 1

    # 简体里夹了几个坏字节：替换符只占一点点，不算乱码
    write_txt(path, "暗标编制要求：正文采用宋体小四号字，行距固定值25磅。" * 50 + "\ufffd\ufffd", "utf-8")
    assert doc.extract_document(path, "txt").unit_count == 1


def test_route_says_so_when_a_txt_is_garbled(api):
    generate = RecordingGenerate(api.tmp, fx.model_output())
    client = api.build(generate=generate)

    response = _upload(client, "繁體.txt", _TRADITIONAL.encode("big5"), "text/plain")

    assert (response.status_code, response.json()["detail"]) == (422, doc.GARBLE_MESSAGE)
    assert generate.seen == [] and _leftovers(api) == []


def test_route_checks_the_file_header_according_to_the_declared_type(api, tmp_path):
    """文件头按「声明的类型」核：pdf 认 %PDF-、docx 认 zip 头；txt 没有固定签名不核，内容是二进制时由抽文本拦下。"""
    client = api.build()
    fake_pdf = _upload(client, "假货.pdf", OLE_MAGIC + b"\x00" * 64)
    assert fake_pdf.status_code == 400
    detail = fake_pdf.json()["detail"]
    assert "文件内容与扩展名 .pdf 不符（首部像旧版 .doc/.xls 等 Office 97-2003 文件）" in detail

    fake_txt = _upload(client, "旧版.txt", OLE_MAGIC + b"\x00" * 64)
    assert fake_txt.status_code == 422 and "不是纯文本" in fake_txt.json()["detail"]

    # 真的 PDF 过得了文件头这一关：之后是因为读不出文字被拒（422），不是文件头那道 400
    samples = tmp_path / "samples"  # 夹具不放临时目录本身
    samples.mkdir()
    scanned = samples / "扫描件.pdf"
    make_pdf(scanned, [None, None])
    real = _upload(client, scanned.name, scanned.read_bytes())
    assert (real.status_code, real.json()["detail"]) == (422, doc.SCANNED_MESSAGE)
    assert _leftovers(api) == []


def test_route_tells_the_sender_to_paste_when_an_oversized_file_is_a_pdf(api, monkeypatch):
    """超过大小上限：扫描件 PDF 动辄几十 MB、本期又不支持——文案里直接说去粘贴文字；别的类型不带这句。"""
    monkeypatch.setattr(api.route, "SCHEME_DOC_MAX_BYTES", 1024 * 1024)
    client = api.build()
    padding = b"\x00" * (1024 * 1024 + 1)

    pdf = _upload(client, "招标文件.pdf", b"%PDF-1.7\n" + padding)
    other = _upload(client, "招标文件.docx", b"PK\x03\x04" + padding)

    assert pdf.status_code == other.status_code == 413
    assert pdf.json()["detail"] == (
        "文件过大（1.0 MB），上传要求文档最大支持 1 MB；扫描件 PDF 往往这么大，本期不支持扫描件，可以直接把要求文字粘贴进来"
    )
    assert other.json()["detail"] == "文件过大（1.0 MB），上传要求文档最大支持 1 MB"
    assert _leftovers(api) == []


def test_reading_the_document_does_not_hold_up_the_event_loop(api, monkeypatch):
    """抽文本是纯 CPU 的活（整本招标文件要一两秒）：在线程里跑，模型调用所在的事件循环线程不被它占着。"""
    threads: dict[str, int] = {}
    real_extract = doc.extract_document

    def recording_extract(path, kind):
        threads["extract"] = threading.get_ident()
        return real_extract(path, kind)

    async def generate(messages):
        threads["model"] = threading.get_ident()
        return json.dumps(fx.model_output(), ensure_ascii=False)

    monkeypatch.setattr(doc, "extract_document", recording_extract)
    client = api.build(generate=generate)

    response = _upload(client, "要求.txt", ("暗标编制要求：\n" + fx.REQUIREMENT_TEXT).encode())

    assert response.status_code == 200, response.text
    assert set(threads) == {"extract", "model"} and threads["extract"] != threads["model"]


def test_parsing_gives_up_when_the_model_is_too_slow_for_the_whole_document(api, monkeypatch):
    """各块的模型调用有总时限：到点取消还在途的调用，按超时报 504（每块自己的超时之外，整批还有一个死线）。"""
    monkeypatch.setattr(doc, "PARSE_DEADLINE_SECONDS", 0.05)
    cancelled: list[bool] = []

    async def slow(messages):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return json.dumps(fx.model_output(), ensure_ascii=False)

    client = api.build(generate=slow)
    started = time.monotonic()

    response = _upload(client, "要求.txt", ("暗标编制要求：\n" + fx.REQUIREMENT_TEXT).encode())

    assert time.monotonic() - started < 5
    assert response.status_code == 504
    assert "AI 解析超时" in response.json()["detail"] and "1 块内容" in response.json()["detail"]
    # 没等那 30 秒：在途的调用被取消了；临时文件照样删
    assert cancelled == [True] and _leftovers(api) == []

