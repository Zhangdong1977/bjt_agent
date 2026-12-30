"""批注文档（任务 20；2026-12-24 重做为「每个问题逐处精确标注」）：
services/blind_check_anchors.py（定位、书签、批注、锚点表）+ services/blind_check_annotate.py（认领、落盘、接口）。

- 纯函数：批注计划（每处问题锚到哪一段 / 节、圈住哪些区间、逐处区间、定不了位的）、区间切成互不交叉、批注文字、
  下载文件名与落盘路径；
- 生成：对构造的 docx 加批注 → 读回（每处问题一条批注且圈住的就是违规文字、逐处区间分开标、交叉区间切开并正确嵌套、
  段落格式标整段、空段落 / 节首 / 文档级 / 页眉页脚、书签与锚点表、上限、文字对不上的段落不加、原文件字节不变）；
- 接口：``POST/GET /blind-check/tasks/{id}/annotated-document`` 的状态码（409 / 404 / 410）、归属校验、重复点击不重复
  生成、旧格式缓存重新生成、下载头、锚点表。库用内存 SQLite（``tests/blind_check_engine_db.py``），不连任何服务。
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from backend.api import blind_check_annotate as annotate_api
from backend.api import deps
from backend.models import BlindCheckItemResult, BlindCheckTask, BlindCheckViolation, Document
from backend.models.blind_check_task import CHANNEL_WEB
from backend.services import blind_check_annotate as ann
from backend.services import blind_check_anchors as anchors
from backend.tests import blind_check_engine_db as db

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 数据：逐项结果 / 违规记录的纯字典（与模型列同名）
# ---------------------------------------------------------------------------


def item(item_id: str, key: str, label: str, *, level: str = "fatal", status: str = "failed", count: int = 0, **extra) -> dict:
    data = {
        "id": item_id, "group_key": "body", "item_key": key, "group_label": "正文", "label": label, "raw": "宋体",
        "expected_display": "宋体", "level": level, "status": status, "violation_count": count,
        "coverage_note": "", "sort_order": 0,
    }
    data.update(extra)
    return data


def violation(
    item_id: str, key: str, paragraph_index, *, char_start=None, char_end=None, story: str = "main", level: str = "fatal",
    section_index=0, actual: str = "黑体", actual_value=None, detail: str = "要求宋体；本段有 3 个字不是：黑体 3 字", **extra
) -> dict:
    data = {
        "id": "v-%s-%s-%s" % (item_id, key, paragraph_index if paragraph_index is not None else story), "item_result_id": item_id,
        "group_key": "body", "item_key": key, "level": level, "paragraph_index": paragraph_index, "char_start": char_start,
        "char_end": char_end, "story": story, "section_index": section_index,
        "location_label": "第 %s 段" % paragraph_index if paragraph_index else story, "excerpt": "原文", "actual_value": actual_value,
        "actual_display": actual, "detail": detail,
    }
    data.update(extra)
    return data


# ---------------------------------------------------------------------------
# 批注计划、逐处区间、区间嵌套（纯函数）
# ---------------------------------------------------------------------------


class TestPlan:
    def test_text_record_uses_sub_spans_clipped_to_the_paragraph(self):
        plan = anchors.plan_annotations(
            [item("i1", "font", "正文字体", count=1)],
            [violation("i1", "font", 2, char_start=0, char_end=9, actual_value=[{"font": "黑体", "chars": 3, "spans": [[0, 2], [5, 20]]}])],
            length_of=lambda index: 6,
        )

        anchor = plan.paragraphs[2][0]
        assert anchor.kind == anchors.KIND_TEXT and anchor.spans == [(0, 2), (5, 6)]
        assert anchor.paragraph_index == 2 and anchor.anchor_paragraph == 2 and anchor.violation_id == "v-i1-font-2"

    def test_paragraph_format_record_covers_the_whole_paragraph(self):
        plan = anchors.plan_annotations(
            [item("i2", "spacing", "正文行距", count=1)],
            [violation("i2", "spacing", 2, actual="", detail="要求固定值25磅；本段实际是1.5倍")],
            length_of=lambda index: 6,
        )

        anchor = plan.paragraphs[2][0]
        assert anchor.kind == anchors.KIND_PARAGRAPH and anchor.spans == [(0, 6)]

    def test_section_header_and_document_records(self):
        items = [item("i1", "margin", "页上边距", count=1), item("i2", "header", "不允许插入页眉页脚", count=1),
                 item("i3", "author", "文档属性·作者", count=1)]
        records = [
            violation("i1", "margin", None, section_index=1),
            violation("i2", "header", None, story="header-1", section_index=1, actual_value={"part": "word/header1.xml"}),
            violation("i3", "author", None, story="document", section_index=None),
        ]

        plan = anchors.plan_annotations(items, records, section_start=lambda index: 6)

        assert [one.kind for one in plan.paragraphs[6]] == ["section"]
        assert plan.paragraphs[6][0].anchor_paragraph == 6 and plan.paragraphs[6][0].spans == [(0, 0)]
        assert [one.kind for one in plan.header_footer] == ["header"] and plan.header_footer[0].anchor_paragraph == 6
        assert [one.kind for one in plan.paragraphs[1]] == ["document"]

    def test_textbox_paragraphs_cannot_be_located_yet(self):
        items, records = [item("i1", "font", "正文字体", count=1)], [violation("i1", "font", 3, char_start=0, char_end=2, story="textbox-1")]

        plan = anchors.plan_annotations(items, records)

        assert plan.paragraphs == {} and plan.header_footer == []
        assert [(one.item["id"], one.record["story"]) for one in plan.unlocated] == [("i1", "textbox-1")]

    def test_failed_and_needs_confirmation_items_are_split(self):
        items = [
            item("i1", "font", "正文字体", count=1),
            item("i2", "heading_font", "标题通用字体", status="needs_confirmation", coverage_note="全文没有用标题样式"),
            item("i3", "toc", "目录", status="not_supported"),
        ]

        plan = anchors.plan_annotations(items, [violation("i1", "font", 2, char_start=0, char_end=2)])

        assert [one["id"] for one in plan.failed_items] == ["i1"]
        assert [one["id"] for one in plan.needs_confirmation] == ["i2"]
        assert list(plan.paragraphs) == [2]  # 需人工确认的检查项没有违规记录，不会有批注


class TestSubSpans:
    def test_adjacent_and_overlapping_spans_merge_and_are_clipped(self):
        record = violation("i1", "font", 1, char_start=1, char_end=10, actual_value=[
            {"font": "黑体", "spans": [[0, 3], [3, 4], [6, 5], [12, 15]]},
            {"font": "楷体", "char_start": 8, "char_end": 11},
        ])

        assert anchors._sub_spans(record) == [(1, 4), (8, 10)]

    def test_falls_back_to_the_record_range(self):
        assert anchors._sub_spans(violation("i1", "font", 1, char_start=2, char_end=5)) == [(2, 5)]
        assert anchors._sub_spans(violation("i1", "font", 1, char_start=2, char_end=5, actual_value=[{"font": "黑体", "spans": [[7, 9]]}])) == [(2, 5)]
        assert anchors._sub_spans(violation("i1", "font", 1, char_start=3, char_end=3)) == []


class TestLaminar:
    def test_crossing_interval_is_split_at_the_inner_end_and_outer_comes_first(self):
        pieces = anchors._laminar([(2, 5, "b"), (0, 10, "a"), (4, 8, "c")])

        assert pieces == [(0, 10, "a"), (2, 5, "b"), (4, 5, "c"), (5, 8, "c")]

    def test_disjoint_intervals_keep_document_order_and_empty_ones_are_dropped(self):
        assert anchors._laminar([(5, 6, "b"), (3, 3, "x"), (0, 2, "a")]) == [(0, 2, "a"), (5, 6, "b")]


# ---------------------------------------------------------------------------
# 批注文字、文件名与路径（纯函数）
# ---------------------------------------------------------------------------


def one_anchor(record: dict, *, item_data: dict | None = None, kind: str = "text") -> anchors.Anchor:
    return anchors.Anchor(kind, violation_id=record["id"], item=item_data or item("i1", "font", "正文字体"), record=record,
                          story=record["story"], anchor_paragraph=record["paragraph_index"])


class TestCommentText:
    def test_text_problem_lists_requirement_and_actual(self):
        text = anchors.comment_text(one_anchor(violation("i1", "font", 3, actual="黑体 3 字")))

        assert text.split("\n") == ["【暗标检查】正文字体", "要求 宋体", "实际 黑体 3 字"]

    def test_detail_fills_in_when_requirement_or_actual_is_missing(self):
        record = violation("i2", "spacing", 3, actual="", detail="要求固定值25磅；本段实际是1.5倍")
        text = anchors.comment_text(one_anchor(record, item_data=item("i2", "spacing", "正文行距", expected_display="固定值25磅"), kind="paragraph"))

        assert text.split("\n") == ["【暗标检查】正文行距", "要求 固定值25磅", "要求固定值25磅；本段实际是1.5倍"]

    def test_section_and_document_prefixes_and_note(self):
        section = one_anchor(violation("i1", "margin", None, actual="2厘米"), item_data=item("i1", "margin", "页上边距", expected_display="2.5厘米"), kind="section")
        document = one_anchor(violation("i3", "author", None, story="document", section_index=None, actual="张三"),
                              item_data=item("i3", "author", "文档属性·作者", expected_display="空"), kind="document")
        document.note = anchors.NOTE_WHOLE_RUN

        assert anchors.comment_text(section).split("\n")[0] == "【暗标检查·本节页面设置】页上边距"
        assert anchors.comment_text(document).split("\n") == ["【暗标检查·文档级】文档属性·作者", "要求 空", "实际 张三", anchors.NOTE_WHOLE_RUN]


class TestPaths:
    def test_download_name(self):
        assert ann.download_name("广西标书.docx") == "广西标书.暗标检查批注.docx"
        assert ann.download_name("a.b.docx") == "a.b.暗标检查批注.docx"
        assert ann.download_name("标书") == "标书.暗标检查批注.docx"
        assert ann.download_name("../etc/passpass") == "_etc_passpass.暗标检查批注.docx"
        assert ann.download_name(None) == "暗标检查文档.暗标检查批注.docx"
        assert ann.download_name("x" * 300 + ".docx") == "x" * 120 + ".暗标检查批注.docx"

    def test_target_path_carries_the_format_version_and_the_manifest_sits_beside_it(self):
        target = ann.annotated_target_path("ws", 42, "task-1")

        assert target.parts[-3:] == ("_blind_check", "annotated", "task-1.v%d.docx" % anchors.ANNOTATION_FORMAT)
        assert ann.manifest_path_for(target).name == "task-1.v%d.anchors.json" % anchors.ANNOTATION_FORMAT
        assert ann.is_current_format(target) and not ann.is_current_format("x/annotated/task-1.docx")
        assert not ann.is_current_format(None) and not ann.is_current_format("")
        with pytest.raises(ann.AnnotateError):
            ann.annotated_target_path("ws", 42, "../escape")


# ---------------------------------------------------------------------------
# 生成：构造一份 docx → 加书签与批注 → 读回
# ---------------------------------------------------------------------------

#: 构造文档的正文段序号：1 封面标题 / 2 三个 run 的段落 / 3 表格里的段落 / 4 空段落 / 5 第一节最后一段 /
#: 6 分节符所在的空段 / 7、8 第二节的两段（python-docx 的 add_section 会补一个带节属性的空段结束前一节）
P_TITLE, P_RUNS, P_TABLE, P_EMPTY, P_LAST, P_BREAK, P_S2_FIRST, P_S2_LAST = 1, 2, 3, 4, 5, 6, 7, 8
RUNS_TEXT = "甲乙丙丁戊己"


def make_docx(path, *, header: str | None = None) -> None:
    from docx import Document
    from docx.enum.section import WD_SECTION

    document = Document()
    document.add_paragraph("封面标题")
    paragraph = document.add_paragraph()
    for piece in ("甲乙", "丙丁戊", "己"):
        paragraph.add_run(piece)
    document.add_table(rows=1, cols=1).cell(0, 0).text = "表格内文字ABC"
    document.add_paragraph()
    document.add_paragraph("最后一行")
    document.add_section(WD_SECTION.NEW_PAGE)
    document.add_paragraph("第二节第一段")
    document.add_paragraph("第二节第二段")
    if header:
        document.sections[0].header.paragraphs[0].text = header
    document.save(str(path))


def build(tmp_path, *, records=None, items=None, max_per_item: int = 0, max_comments: int = 3000, header: str | None = None):
    source = tmp_path / "标书.docx"
    make_docx(source, header=header)
    rows = records if records is not None else [violation("i1", "font", P_RUNS, char_start=2, char_end=5)]
    items = items if items is not None else [item("i1", "font", "正文字体", count=len(rows))]
    out = tmp_path / "out"
    out.mkdir()
    output, manifest = out / "annotated.docx", out / "annotated.anchors.json"
    before = source.read_bytes()
    stats = anchors.build_annotated_document(
        source, output, items, rows, max_per_item=max_per_item, max_comments=max_comments, manifest_path=manifest
    )
    assert source.read_bytes() == before  # 原文件字节不变
    return source, output, manifest, stats


def by_paragraph(output) -> dict:
    grouped: dict = {}
    for comment in anchors.read_annotations(output):
        grouped.setdefault(comment["paragraph_index"], []).append(comment)
    return grouped


def anchored(output, paragraph_index: int) -> list:
    """这一段上的批注各自圈住的文字，按批注起点的先后。"""
    return [comment["anchored_text"] for comment in by_paragraph(output)[paragraph_index]]


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def assert_properly_nested(path) -> None:
    """批注范围标记必须是正确嵌套的（先开始的最后结束）：Word / WPS 对交叉的范围处理不可预期。"""
    import zipfile

    from lxml import etree

    with zipfile.ZipFile(path) as archive:
        for name in ("word/document.xml", "word/header1.xml"):
            if name not in archive.namelist():
                continue
            stack: list = []
            for element in etree.fromstring(archive.read(name)).iter():
                if element.tag == _W + "commentRangeStart":
                    stack.append(element.get(_W + "id"))
                elif element.tag == _W + "commentRangeEnd":
                    assert stack and stack[-1] == element.get(_W + "id"), "批注范围交叉：%s 对 %s" % (stack, element.get(_W + "id"))
                    stack.pop()
            assert not stack


class TestBuild:
    def test_each_problem_gets_its_own_comment_on_its_own_text(self, tmp_path):
        items = [item("i1", "font", "正文字体", count=2), item("i2", "size", "正文字号", expected_display="四号", count=1)]
        _source, output, _manifest, stats = build(tmp_path, items=items, records=[
            violation("i1", "font", P_RUNS, char_start=2, char_end=5, actual="黑体 3 字"),
            violation("i2", "size", P_RUNS, char_start=3, char_end=5, actual="小四 2 字", detail="要求四号；本段有 2 个字不是：小四 2 字"),
            violation("i1", "font", P_TABLE, char_start=0, char_end=3, actual="黑体 3 字"),
        ])

        grouped = by_paragraph(output)
        # 3 处问题 3 条批注；第 1 段上没有文首汇总
        assert stats.comment_count == 3 == anchors.count_comments_in_file(output) == len(anchors.read_annotations(output))
        assert (stats.located, stats.annotated, stats.precise, stats.unlocated) == (3, 3, 3, [])
        assert set(grouped) == {P_RUNS, P_TABLE}
        font = next(one for one in grouped[P_RUNS] if one["text"].startswith("【暗标检查】正文字体"))
        size = next(one for one in grouped[P_RUNS] if one["text"].startswith("【暗标检查】正文字号"))
        assert font["anchored_text"] == "丙丁戊" and font["text"].split("\n") == ["【暗标检查】正文字体", "要求 宋体", "实际 黑体 3 字"]
        assert size["anchored_text"] == "丁戊"
        # 表格里的段落（段序号含表格内段落）；范围落在 run 中间：切开 run 再锚
        assert grouped[P_TABLE][0]["anchored_text"] == "表格内"
        assert_properly_nested(output)

    def test_sub_spans_are_annotated_one_by_one_and_leave_compliant_text_alone(self, tmp_path):
        record = violation("i1", "font", P_RUNS, char_start=0, char_end=6, actual="黑体 3 字",
                           actual_value=[{"font": "黑体", "chars": 3, "spans": [[0, 2], [5, 6]]}])
        _source, output, _manifest, stats = build(tmp_path, records=[record])

        assert anchored(output, P_RUNS) == ["甲乙", "己"]  # 中间的「丙丁戊」合规，不圈
        assert (stats.comment_count, stats.located, stats.bookmark_count) == (2, 1, 2)
        entry = stats.manifest["anchors"][0]
        assert (entry["kind"], entry["precise"], entry["comments"], entry["violation_id"]) == ("text", True, 2, record["id"])
        marks = anchors.read_bookmarks(output)
        assert [(span["start"], span["end"]) for span in entry["spans"]] == [("_bc1a", "_bc1b"), ("_bc2a", "_bc2b")]
        assert [marks[span["start"]]["text"] for span in entry["spans"]] == ["甲乙", "己"]
        assert [span["text"] for span in entry["spans"]] == ["甲乙", "己"]  # 锚点表里带着文字：插件按它在 Word 里找
        assert all(marks[span["end"]] is marks[span["start"]] for span in entry["spans"])

    def test_crossing_ranges_are_split_and_properly_nested(self, tmp_path):
        items = [item("i1", "font", "正文字体", count=1), item("i2", "size", "正文字号", expected_display="四号", count=1)]
        _source, output, _manifest, stats = build(tmp_path, items=items, records=[
            violation("i1", "font", P_RUNS, char_start=1, char_end=4),
            violation("i2", "size", P_RUNS, char_start=3, char_end=6, actual="小四 3 字"),
        ])

        # 「乙丙丁」与「丁戊己」在第 4 个字上交叉：后者在内层区间的终点处切开，变成「丁」+「戊己」两条，圈住的文字不多不少
        assert anchored(output, P_RUNS) == ["乙丙丁", "丁", "戊己"]
        assert stats.comment_count == 3 and stats.located == 2
        assert [len(one.comment_ids) for one in stats.anchors] == [1, 2]
        assert_properly_nested(output)
        from docx import Document

        assert Document(str(output)).paragraphs[1].text == RUNS_TEXT  # 切开 run 不改文字

    def test_paragraph_format_problem_anchors_the_whole_paragraph(self, tmp_path):
        items = [item("i2", "spacing", "正文行距", expected_display="固定值25磅", count=1)]
        _source, output, _manifest, stats = build(tmp_path, items=items, records=[
            violation("i2", "spacing", P_RUNS, actual="", detail="要求固定值25磅；本段实际是1.5倍"),
        ])

        comment = by_paragraph(output)[P_RUNS][0]
        assert comment["anchored_text"] == RUNS_TEXT
        assert comment["text"].split("\n") == ["【暗标检查】正文行距", "要求 固定值25磅", "要求固定值25磅；本段实际是1.5倍"]
        assert (stats.whole_paragraph, stats.precise, stats.manifest["anchors"][0]["kind"]) == (1, 0, "paragraph")
        assert stats.manifest["anchors"][0]["spans"][0]["text"] == RUNS_TEXT

    def test_empty_paragraph_gets_a_point_marker_and_a_comment(self, tmp_path):
        _source, output, _manifest, stats = build(tmp_path, records=[violation("i1", "font", P_EMPTY, char_start=0, char_end=0, actual="黑体 1 字")])

        comment = by_paragraph(output)[P_EMPTY][0]
        assert comment["anchored_text"] == "" and comment["text"].startswith("【暗标检查】正文字体")
        marks = anchors.read_bookmarks(output)
        start, end = stats.manifest["anchors"][0]["spans"][0]["start"], stats.manifest["anchors"][0]["spans"][0]["end"]
        assert marks[start]["text"] == "" and marks[start]["paragraph_index"] == marks[end]["paragraph_index"] == P_EMPTY

    def test_section_and_document_problems_hang_on_the_first_paragraph(self, tmp_path):
        items = [item("i1", "margin", "页上边距", group_key="pagesetup", group_label="页面设置", expected_display="2.5厘米", count=1),
                 item("i2", "author", "文档属性·作者", expected_display="空", count=1)]
        _source, output, _manifest, stats = build(tmp_path, items=items, records=[
            violation("i1", "margin", None, section_index=1, actual="2厘米", detail="要求上边距2.5厘米；第 2 节实际是2厘米"),
            violation("i2", "author", None, story="document", section_index=None, actual="张三"),
        ])

        grouped = by_paragraph(output)
        # 第 2 节的页面设置挂在第 2 节的第 1 段（第 6 段）上，批注写明「本节」；文档属性挂在第 1 段上
        assert [one["text"].split("\n")[0] for one in grouped[P_S2_FIRST]] == ["【暗标检查·本节页面设置】页上边距"]
        assert grouped[P_TITLE][0]["text"].startswith("【暗标检查·文档级】文档属性·作者")
        assert sorted(entry["kind"] for entry in stats.manifest["anchors"]) == ["document", "section"]
        assert [(entry["kind"], entry["anchor_paragraph"], entry["section_index"]) for entry in stats.manifest["anchors"]] == [
            ("document", P_TITLE, None), ("section", P_S2_FIRST, 1),
        ]
        marks = anchors.read_bookmarks(output)
        section_entry = stats.manifest["anchors"][1]
        assert marks[section_entry["spans"][0]["start"]]["text"] == ""  # 节首是零长度标记：预览按它给页面加框
        assert marks[section_entry["spans"][0]["start"]]["paragraph_index"] == P_S2_FIRST
        assert stats.section_level == 2 and stats.comment_count == 2

    def test_header_problem_is_annotated_inside_the_header(self, tmp_path):
        header = "某某公司 技术标"
        items = [item("i3", "header", "不允许插入页眉页脚", group_key="pagesetup", group_label="页面设置", expected_display="不允许", count=1)]
        records = [violation("i3", "header", None, story="header-1", section_index=0, actual="「%s」" % header,
                             actual_value={"kind": "header", "part": "word/header1.xml"}, detail="要求不允许插入页眉页脚；页眉有内容")]
        _source, output, _manifest, stats = build(tmp_path, items=items, records=records, header=header)

        comments = anchors.read_annotations(output)
        assert len(comments) == 1 and (comments[0]["part"], comments[0]["paragraph_index"]) == ("header1.xml", None)
        assert comments[0]["anchored_text"] == header and comments[0]["text"].startswith("【暗标检查】不允许插入页眉页脚")
        entry = stats.manifest["anchors"][0]
        assert (entry["kind"], entry["story"], entry["paragraph_index"], entry["anchor_paragraph"]) == ("header", "header-1", None, P_TITLE)
        marks = anchors.read_bookmarks(output)[entry["spans"][0]["start"]]
        assert (marks["text"], marks["part"], marks["paragraph_index"]) == (header, "header1.xml", None)
        assert entry["spans"][0]["text"] == header
        assert stats.header_footer == 1 and stats.comment_count == 1

    def test_every_span_has_an_end_marker_bookmark_right_after_its_range(self, tmp_path):
        """页面预览的渲染器只把 bookmarkStart 渲染成元素、不渲染 bookmarkEnd：每个区间的终点必须真有一个「…b」书签
        紧跟在区间之后（正文、页眉、零长度的节首标记都要有）。2026-12-24 之前清单里登记了终点、文档里却没有。"""
        import zipfile

        from lxml import etree

        header = "某某公司 技术标"
        items = [item("i1", "font", "正文字体", count=1),
                 item("i2", "margin", "页上边距", group_key="pagesetup", group_label="页面设置", count=1),
                 item("i3", "header", "不允许插入页眉页脚", group_key="pagesetup", group_label="页面设置", count=1)]
        _source, output, _manifest, stats = build(tmp_path, items=items, header=header, records=[
            violation("i1", "font", P_RUNS, char_start=2, char_end=5, actual="黑体 3 字"),
            violation("i2", "margin", None, section_index=0, actual="2厘米"),
            violation("i3", "header", None, story="header-1", section_index=0, actual="「%s」" % header,
                      actual_value={"kind": "header", "part": "word/header1.xml"}),
        ])
        tag = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        marks = {}
        with zipfile.ZipFile(output) as archive:
            for name in archive.namelist():
                if not (name.startswith("word/") and name.endswith(".xml")):
                    continue
                marks[name] = [
                    (element.tag, element.get(tag + "id"), element.get(tag + "name"))
                    for element in etree.fromstring(archive.read(name)).iter()
                    if element.tag in (tag + "bookmarkStart", tag + "bookmarkEnd")
                ]
        spans = [span for entry in stats.manifest["anchors"] for span in entry["spans"]]
        assert sorted(entry["kind"] for entry in stats.manifest["anchors"]) == ["header", "section", "text"]
        assert len(spans) == 3 and stats.bookmark_count == 3
        for span in spans:
            first, last = span["start"], span["end"]
            parts = [name for name, marks_ in marks.items() if any(mark[2] == first for mark in marks_)]
            assert len(parts) == 1, (span, marks)
            sequence = marks[parts[0]]
            start = next(index for index, mark in enumerate(sequence) if mark[2] == first)
            end = next(index for index, mark in enumerate(sequence) if index > start and mark[0] == tag + "bookmarkEnd" and mark[1] == sequence[start][1])
            # 起点书签 a 的结束之后紧跟终点标记 b（零长度的一对）
            assert sequence[end + 1][0] == tag + "bookmarkStart" and sequence[end + 1][2] == last, (span, sequence)
            assert sequence[end + 2][:2] == (tag + "bookmarkEnd", sequence[end + 1][1])
        read = anchors.read_bookmarks(output)
        assert all(read[span["start"]] is read[span["end"]] for span in spans)

    def test_limits_skip_comments_but_keep_bookmarks(self, tmp_path):
        items = [item("i1", "font", "正文字体", count=3)]
        records = [violation("i1", "font", n, char_start=0, char_end=2) for n in (P_LAST, P_RUNS, P_TABLE)]  # 故意乱序给

        _source, output, _manifest, stats = build(tmp_path, items=items, records=records, max_per_item=2)

        # 按文档位置前 2 处（第 2、3 段）加批注；第 5 段那条只放书签
        assert (stats.comment_count, stats.located, stats.skipped_by_limit, stats.bookmark_count) == (2, 3, 1, 3)
        assert set(by_paragraph(output)) == {P_RUNS, P_TABLE}
        assert [entry["comments"] for entry in stats.manifest["anchors"]] == [1, 1, 0]
        assert stats.manifest["counts"]["skipped_by_limit"] == 1

        cap = tmp_path / "cap"
        cap.mkdir()
        _source, output, _manifest, stats = build(cap, items=items, records=records, max_comments=1)

        assert (stats.comment_count, stats.located, stats.skipped_by_limit, stats.bookmark_count) == (1, 3, 2, 3)

    def test_paragraph_that_cannot_be_verified_is_skipped(self, tmp_path, monkeypatch):
        real = anchors.visible_text_of
        monkeypatch.setattr(  # 第 2 段的文字「对不上」：宁可漏，也不错段
            anchors, "visible_text_of",
            lambda paragraph, kit: "完全不同的文字" if real(paragraph, kit).startswith("甲乙") else real(paragraph, kit),
        )

        _source, output, _manifest, stats = build(tmp_path, records=[
            violation("i1", "font", P_RUNS, char_start=0, char_end=1), violation("i1", "font", P_TABLE, char_start=0, char_end=1),
        ])

        assert stats.unlocated == ["v-i1-font-2"] and stats.manifest["unlocated"] == ["v-i1-font-2"]
        assert set(by_paragraph(output)) == {P_TABLE} and P_RUNS not in {
            one["paragraph_index"] for one in anchors.read_bookmarks(output).values()
        }

    def test_nothing_to_annotate_and_unreadable_source(self, tmp_path):
        source = tmp_path / "标书.docx"
        make_docx(source)
        with pytest.raises(ann.AnnotateError) as caught:
            anchors.build_annotated_document(source, tmp_path / "a.docx", [item("i1", "font", "正文字体")], [])
        assert caught.value.status_code == 404

        broken = tmp_path / "broken.docx"
        broken.write_bytes(b"not a docx at all")
        with pytest.raises(ann.AnnotateError) as caught:
            anchors.build_annotated_document(broken, tmp_path / "b.docx", [item("i1", "font", "正文字体")], [violation("i1", "font", 2)])
        assert caught.value.status_code == 422

    def test_comment_already_in_the_source_is_kept_and_ranges_do_not_cross(self, tmp_path):
        from docx import Document

        source = tmp_path / "带批注.docx"
        make_docx(source)
        document = Document(str(source))
        document.add_comment(runs=document.paragraphs[1].runs[1:], text="原文档自带的批注", author="某人")  # 盖住「丙丁戊己」
        document.save(str(source))
        output = tmp_path / "out.docx"

        # 本次的批注盖住「甲乙丙丁戊」，与自带的那条交叉——加完后本次的范围扩大到包住自带的那条，不交叉
        stats = anchors.build_annotated_document(
            source, output, [item("i1", "font", "正文字体", count=1)], [violation("i1", "font", P_RUNS, char_start=0, char_end=4)]
        )

        reopened = Document(str(output))
        mine = [one for one in anchors.read_annotations(output) if one["text"].startswith("【暗标检查】")]
        assert stats.comment_count == 1 and len(reopened.comments) == 2
        assert "原文档自带的批注" in [comment.text for comment in reopened.comments]
        assert mine[0]["anchored_text"] == RUNS_TEXT and reopened.paragraphs[1].text == RUNS_TEXT
        assert stats.anchors[0].precise is False  # 为了不交叉圈多了两个字符，锚点表里如实标成不精确
        assert_properly_nested(output)

    def test_manifest_is_written_in_document_order_and_lists_what_could_not_be_located(self, tmp_path):
        items = [item("i1", "font", "正文字体", count=4)]
        records = [
            violation("i1", "font", P_LAST, char_start=0, char_end=2), violation("i1", "font", P_TITLE, char_start=0, char_end=2),
            violation("i1", "font", P_TABLE, char_start=0, char_end=2), violation("i1", "font", 3, char_start=0, char_end=2, story="textbox-1"),
        ]

        _source, _output, manifest, stats = build(tmp_path, items=items, records=records)

        data = json.loads(manifest.read_text(encoding="utf-8"))
        assert data == stats.manifest and data["format"] == anchors.ANNOTATION_FORMAT
        assert [entry["anchor_paragraph"] for entry in data["anchors"]] == [P_TITLE, P_TABLE, P_LAST]
        assert data["unlocated"] == ["v-i1-font-3"]
        assert data["counts"]["located"] == 3 and data["counts"]["unlocated"] == 1 and data["comment_count"] == 3
        assert all(entry["spans"] and entry["spans"][0]["start"].startswith(anchors.BOOKMARK_PREFIX) for entry in data["anchors"])


# ---------------------------------------------------------------------------
# 接口：FastAPI TestClient + 内存 SQLite（任务、逐项结果、违规记录、待检文档四张表）
# ---------------------------------------------------------------------------

USER_ID, OTHER_USER_ID = "user-1", "user-2"
TASK_ID = "task-1"
DOC_ID = "doc-1"
TARGET_NAME = "%s.v%d.docx" % (TASK_ID, anchors.ANNOTATION_FORMAT)


def seed(session: Session, tmp_path, *, status: str = "completed", records=None, user_id: str = USER_ID,
         task_id: str = TASK_ID, document: bool = True, file_exists: bool = True) -> str:
    """一个已完成的任务 + 一份待检文档（文件落在 tmp_path）+ 默认 2 条违规记录。返回原文件路径。"""
    for table in (BlindCheckViolation.__table__, BlindCheckItemResult.__table__, BlindCheckTask.__table__, Document.__table__):
        session.execute(table.delete())
    source = tmp_path / "upload" / "original.docx"
    source.parent.mkdir(parents=True, exist_ok=True)
    make_docx(source)
    if not file_exists:
        source.unlink()
    if document:
        session.add(Document(
            id=DOC_ID, project_id=None, owner_user_id=user_id, source="blind_check", doc_type="blind_check",
            original_filename="广西标书.docx", file_path=str(source), status="ready",
        ))
    session.add(BlindCheckTask(id=task_id, user_id=user_id, requirement_text="", channel=CHANNEL_WEB, status=status,
                               document_id=DOC_ID if document else None, summary={"total_violations": 2}))
    if records is None:
        session.add(BlindCheckItemResult(
            id="ir-1", task_id=task_id, group_key="body", item_key="font_names", group_label="正文", label="正文字体",
            raw="宋体", level="fatal", level_source="official", status="failed", violation_count=2, sort_order=1,
        ))
        session.flush()
        for n, (start, end) in enumerate(((2, 5), (0, 3)), start=1):
            session.add(BlindCheckViolation(
                id="vr-%d" % n, task_id=task_id, item_result_id="ir-1", group_key="body", item_key="font_names",
                level="fatal", paragraph_index=(P_RUNS, P_TABLE)[n - 1], char_start=start, char_end=end, story="main",
                section_index=0, location_label="第 %d 段" % n, actual_display="黑体 3 字", detail="要求宋体；本段有 3 个字不是：黑体 3 字",
            ))
    else:
        for row in records:
            session.add(row)
    session.commit()
    session.expire_all()
    return str(source)


@pytest.fixture
def store(tmp_path):
    """内存库（配置由 autouse 的 fake_settings 换成 pytest 临时目录）。

    收尾时查一遍仓库真实的 ``workspace/user-1/``：测试期间那里不该出现新文件——出现过就说明配置没换掉，
    接口把批注件写进了真实 workspace。
    """
    started = time.time()
    real_user_dir = ann.Path(annotate_api.__file__).resolve().parents[2] / "workspace" / "user-1"
    engine = db.memory_engine((BlindCheckTask.__table__, BlindCheckItemResult.__table__, BlindCheckViolation.__table__, Document.__table__))
    with Session(engine) as session:
        yield session
    engine.dispose()
    written = [str(path) for path in real_user_dir.rglob("*") if path.is_file() and path.stat().st_mtime >= started]
    assert not written, "测试把文件写进了真实 workspace：%s" % written


@pytest.fixture(autouse=True)
def fake_settings(monkeypatch, tmp_path):
    """把接口读到的配置换成指向 pytest 临时目录的假配置（本文件每个测试都生效）。

    ``get_settings`` 在接口里是直接调用、不是 FastAPI 依赖，必须 patch 模块上的名字；否则接口会按真实配置把批注件
    写进仓库的 ``workspace/`` 目录。测试里**不要** ``monkeypatch.undo()``——它会连这个 patch 一起撤掉。
    """
    fake = SimpleNamespace(
        workspace_path=tmp_path / "ws", blind_check_annotate_max_per_item=0, blind_check_annotate_max_comments=3000,
        blind_check_annotate_wait_seconds=5,
    )
    monkeypatch.setattr(annotate_api, "get_settings", lambda: fake)
    assert annotate_api.get_settings() is fake  # 没有真正换掉的话，接口会往真实 workspace 里写文件
    return fake


def client(session: Session, tmp_path, *, user_id: str = USER_ID, wait_seconds: float = 5) -> TestClient:
    annotate_api.get_settings().blind_check_annotate_wait_seconds = wait_seconds
    app = FastAPI()
    app.include_router(annotate_api.router, prefix="/api")
    shim = db.AsyncSessionShim(session)
    app.dependency_overrides[deps.get_db_session] = lambda: shim
    app.dependency_overrides[deps.get_current_active_user] = lambda: SimpleNamespace(id=user_id)
    return TestClient(app)


URL = "/api/blind-check/tasks/%s/annotated-document" % TASK_ID
MANIFEST_NAME = TARGET_NAME[:-len(".docx")] + ".anchors.json"


def task_row(session: Session, task_id: str = TASK_ID) -> BlindCheckTask:
    session.expire_all()
    return session.get(BlindCheckTask, task_id)


def generated_dir(tmp_path):
    return tmp_path / "ws" / USER_ID / "_blind_check" / "annotated"


def make_pair(session: Session, source: str, target) -> None:
    """在 ``target`` 上生成一对完整的「批注文档 + 锚点表」（模拟别的请求刚生成完落下的文件）。"""
    items = [ann._row_dict(row, ann._ITEM_FIELDS) for row in session.query(BlindCheckItemResult).order_by(BlindCheckItemResult.sort_order)]
    records = [ann._row_dict(row, ann._RECORD_FIELDS) for row in session.query(BlindCheckViolation)]
    target.parent.mkdir(parents=True, exist_ok=True)
    anchors.build_annotated_document(source, target, items, records, manifest_path=ann.manifest_path_for(target))


class TestApi:
    def test_post_generates_the_document_with_its_manifest_and_reports_anchors(self, store, tmp_path):
        seed(store, tmp_path)

        response = client(store, tmp_path).post(URL)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["task_id"] == TASK_ID and body["file_name"] == "广西标书.暗标检查批注.docx"
        assert (body["comment_count"], body["located_count"], body["annotated_count"], body["unlocated_count"]) == (2, 2, 2, 0)
        assert body["skipped_by_limit"] == 0 and body["cached"] is False
        assert body["size_bytes"] > 0 and isinstance(body["generation_ms"], int) and body["generated_at"]
        # 锚点表：两处问题各一条（按文档顺序），书签名在文件里对得上
        assert [(entry["violation_id"], entry["kind"], entry["anchor_paragraph"]) for entry in body["anchors"]] == [
            ("vr-1", "text", P_RUNS), ("vr-2", "text", P_TABLE),
        ]
        assert all(len(entry["spans"]) == 1 and entry["precise"] for entry in body["anchors"])
        row = task_row(store)
        expected = generated_dir(tmp_path) / TARGET_NAME
        assert row.annotated_file_path == str(expected) and row.annotated_generated_at is not None
        assert expected.is_file() and (expected.parent / MANIFEST_NAME).is_file()
        # 落盘位置旁边只有这一对文件，不留临时文件
        assert sorted(path.name for path in expected.parent.iterdir()) == sorted([TARGET_NAME, MANIFEST_NAME])
        marks = anchors.read_bookmarks(expected)
        assert [marks[entry["spans"][0]["start"]]["text"] for entry in body["anchors"]] == ["丙丁戊", "表格内"]

    def test_get_downloads_with_the_chinese_file_name_and_does_not_regenerate(self, store, tmp_path, monkeypatch):
        seed(store, tmp_path)
        calls = []
        real = ann.build_annotated_document
        monkeypatch.setattr(ann, "build_annotated_document", lambda *a, **k: calls.append(1) or real(*a, **k))
        http = client(store, tmp_path)
        first = http.post(URL).json()
        before = os.stat(task_row(store).annotated_file_path).st_mtime_ns

        response = http.get(URL)
        again = http.post(URL).json()

        assert response.status_code == 200
        assert response.content[:2] == b"PK"  # 是一份 docx（zip）
        assert response.headers["content-type"] == "application/octet-stream"
        assert "filename*=utf-8''" in response.headers["content-disposition"]
        assert "%E5%B9%BF%E8%A5%BF%E6%A0%87%E4%B9%A6" in response.headers["content-disposition"]  # 「广西标书」
        assert anchors.count_comments_in_file(task_row(store).annotated_file_path) == 2
        # 重复点击不重复生成：POST → GET → POST 只生成一次，后两次拿的是同一对文件（锚点表从盘上读回，内容一致）
        assert len(calls) == 1
        assert again["cached"] is True and again["generation_ms"] is None
        assert again["generated_at"][:26] == first["generated_at"][:26]  # SQLite 读回的时间不带时区，只比到微秒
        assert again["comment_count"] == 2 and again["skipped_by_limit"] == 0
        assert again["anchors"] == first["anchors"]
        assert os.stat(task_row(store).annotated_file_path).st_mtime_ns == before

    def test_unfinished_task_is_409(self, store, tmp_path):
        seed(store, tmp_path, status="running")

        http = client(store, tmp_path)

        assert http.post(URL).status_code == 409 and http.get(URL).status_code == 409
        assert task_row(store).annotated_file_path is None

    def test_task_without_violations_is_404(self, store, tmp_path):
        seed(store, tmp_path, records=[])

        response = client(store, tmp_path).post(URL)

        assert response.status_code == 404 and "没有发现可批注" in response.json()["detail"]
        assert task_row(store).annotated_file_path is None

    def test_ownership_is_checked_like_the_report_endpoints(self, store, tmp_path):
        seed(store, tmp_path)

        http = client(store, tmp_path, user_id=OTHER_USER_ID)

        assert http.post(URL).status_code == 404 and http.get(URL).status_code == 404
        assert http.post(URL).json()["detail"] == "暗标检查任务不存在或无权访问"
        assert client(store, tmp_path).post("/api/blind-check/tasks/no-such-task/annotated-document").status_code == 404
        assert task_row(store).annotated_file_path is None  # 别人点过也不会替他生成

    def test_generated_file_gone_is_410(self, store, tmp_path):
        seed(store, tmp_path)
        gone = generated_dir(tmp_path) / TARGET_NAME  # 当前格式、生成过、文件却不在：归档下线了
        row = task_row(store)
        row.annotated_file_path, row.annotated_generated_at = str(gone), ann.utc_now()
        store.commit()

        http = client(store, tmp_path)

        assert http.post(URL).status_code == 410 and http.get(URL).status_code == 410
        assert "已归档下线" in http.post(URL).json()["detail"] and not gone.exists()

    def test_original_gone_is_410(self, store, tmp_path):
        seed(store, tmp_path, file_exists=False)
        http = client(store, tmp_path)
        assert http.post(URL).status_code == 410 and "待检文档已不存在" in http.post(URL).json()["detail"]

        seed(store, tmp_path, document=False)
        assert client(store, tmp_path).post(URL).status_code == 410

    def test_waits_for_the_request_that_is_generating(self, store, tmp_path, monkeypatch):
        source = seed(store, tmp_path)
        claimed = generated_dir(tmp_path) / TARGET_NAME
        claimed.parent.mkdir(parents=True)
        task_row(store).annotated_file_path = str(claimed)  # 另一个请求已认领、还没写完
        store.commit()
        calls = []
        monkeypatch.setattr(ann, "build_annotated_document", lambda *a, **k: calls.append(1))
        pair = tmp_path / "pair" / "pair.v2.docx"
        make_pair(store, source, pair)  # 「另一个请求」写出来的是完整的一对

        def finish() -> None:
            shutil.copy(pair, claimed)
            shutil.copy(ann.manifest_path_for(pair), ann.manifest_path_for(claimed))

        timer = threading.Timer(0.3, finish)
        timer.start()
        response = client(store, tmp_path, wait_seconds=5).post(URL)
        timer.join()

        assert response.status_code == 200 and response.json()["cached"] is True and calls == []
        assert [entry["violation_id"] for entry in response.json()["anchors"]] == ["vr-1", "vr-2"]

    def test_takes_over_a_stale_claim(self, store, tmp_path):
        seed(store, tmp_path)
        stale = generated_dir(tmp_path) / TARGET_NAME  # 上一次认领后生成中断了：有路径、没有生成时间、没有文件
        task_row(store).annotated_file_path = str(stale)
        store.commit()

        response = client(store, tmp_path, wait_seconds=0).post(URL)

        assert response.status_code == 200 and response.json()["cached"] is False
        assert stale.is_file() and ann.manifest_path_for(stale).is_file()
        assert task_row(store).annotated_generated_at is not None

    def test_old_format_cache_is_regenerated_and_the_old_file_removed(self, store, tmp_path):
        seed(store, tmp_path)
        old = generated_dir(tmp_path) / (TASK_ID + ".docx")  # 旧做法生成的批注件（文首汇总 + 每项封顶 20 处）
        old.parent.mkdir(parents=True)
        old.write_bytes(b"old")
        row = task_row(store)
        row.annotated_file_path, row.annotated_generated_at = str(old), ann.utc_now()
        store.commit()

        response = client(store, tmp_path).post(URL)

        assert response.status_code == 200 and response.json()["cached"] is False
        # 任务行改指新文件，旧文件删掉；旧文件不在了也不会再被当成「已归档」
        assert task_row(store).annotated_file_path == str(generated_dir(tmp_path) / TARGET_NAME)
        assert not old.exists() and (generated_dir(tmp_path) / TARGET_NAME).is_file()
        assert client(store, tmp_path).post(URL).json()["cached"] is True

    def test_failed_generation_releases_the_claim(self, store, tmp_path, monkeypatch):
        seed(store, tmp_path)

        def boom(*_args, **_kwargs):
            raise RuntimeError("disk full")

        real = ann.build_annotated_document
        monkeypatch.setattr(ann, "build_annotated_document", boom)
        response = client(store, tmp_path).post(URL)

        assert response.status_code == 500 and response.json()["detail"] == "生成批注文档失败，请稍后重试"
        assert task_row(store).annotated_file_path is None and task_row(store).annotated_generated_at is None
        monkeypatch.setattr(ann, "build_annotated_document", real)  # 只换回这一个；不要 undo（会连配置的 patch 一起撤掉）
        assert client(store, tmp_path).post(URL).status_code == 200  # 下一次点击可以立刻重试
