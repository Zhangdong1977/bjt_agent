"""批注文档的锚点核心（任务 20；2026-12-24 按「每个问题逐处精确标注」重做，doc/workspace/49 §4.4）。

给一份待检 docx 加批注：读任务的逐项结果与违规记录，把**每处问题**标到它出问题的文字上。原文件只读，
结果写到另一份文件（副本）。接口、认领与落盘在 ``blind_check_annotate.py``。

**每处问题一条批注，圈住的就是出问题的文字**（旧做法是「文首一条汇总 + 同段合并一条 + 每项封顶 20 处」，
绝大多数问题只出现在文首汇总里）：

- 字体 / 字号 / 颜色 / 特殊字符这类带字符偏移的记录：锚到违规文字；记录的 ``actual_value`` 里带逐处区间
  （``spans``）时按区间分开标，中间合规的文字不圈；同一处有几个区间就是几条批注（同一段批注文字）。
- 行距 / 对齐 / 缩进这类段落格式：锚到整段文字（问题在段落本身，没有更小的文字单位）；空段落锚到段首。
- 页眉 / 页脚里的问题：锚到该页眉 / 页脚部件的文字上（批注写在页眉页脚部件里）。
- 页面设置（页边距 / 纸张 / 页码…）这类没有文字的问题：挂在所在节的第 1 段上，批注写明「本节」。
- 文档属性这类文档级问题：挂在第 1 段上，批注写明「文档级」。
- 交叉的区间（甲从第 3 字到第 10 字、乙从第 7 字到第 15 字）：Word 的批注范围必须正确嵌套，所以把后开的
  那条在内层区间的终点处切开，变成相邻的两条批注——圈住的文字一点不多、一点不少。
- 不再有文首汇总批注；需人工确认的检查项不加批注（没有具体位置）。

**预览锚点**：每个区间两头各放一个隐藏书签（``_bc12a`` / ``_bc12b``），并生成一份锚点表（:func:`make_manifest`）：
哪条问题、什么种类、书签叫什么。页面预览用浏览器渲染这份批注文档时，按书签名在渲染结果里找到位置——
不用自己再算一遍「第几段第几个字」。书签不受批注上限约束。

定位口径与任务 03 的文档模型一致（正文故事、段序号从 1 起、含表格内段落、不含文本框）：先用与文档模型
**同一条遍历规则**在 python-docx 的 XML 树里找到第 N 段，再拿文档模型（``load_docx``）核对这一段的文字——
文字对不上就不标（宁可漏、不错段）；字符偏移不在这里重算：把文档模型里这一段的 run 与 XML 里的 ``w:r``
按文字逐个对齐，直接用模型给的偏移，再在每个区间的边界处把纯文字 run 切开，批注就能圈到具体的字。
文本框里的段落现在定位不到，只在锚点表里列为「未定位」。

上限（防 Word 打开几千条批注时卡死）：``max_comments`` 是整份文档最多加多少条批注、``max_per_item`` 是每个
检测项最多给多少处加批注（0 = 不限）；超出的只放书签不加批注，计数报给页面。

python-docx 与文档模型包都是**延迟导入**：这两个包只在生成批注时用得到，缺了 / 版本不够只让这一个功能失败，
不影响接口进程启动。
"""

from __future__ import annotations

import copy
import json
import os
import re
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Mapping, Optional

#: 批注的作者
AUTHOR = "暗标检查"
#: 正文 / 文字类批注的开头
PARAGRAPH_PREFIX = "【暗标检查】"
#: 挂在节首的批注的开头（页面设置类问题）
SECTION_PREFIX = "【暗标检查·本节页面设置】"
#: 挂在文首的批注的开头（文档属性这类文档级问题）
DOCUMENT_PREFIX = "【暗标检查·文档级】"
MAIN_STORY = "main"
DOCUMENT_STORY = "document"
FAILED = "failed"
NEEDS_CONFIRMATION = "needs_confirmation"

#: 锚点种类
KIND_TEXT = "text"  # 违规文字（带字符偏移）
KIND_PARAGRAPH = "paragraph"  # 整段（段落格式）
KIND_SECTION = "section"  # 所在节的第 1 段（页面设置）
KIND_HEADER = "header"
KIND_FOOTER = "footer"
KIND_DOCUMENT = "document"  # 第 1 段（文档属性）
ANCHOR_KINDS = (KIND_TEXT, KIND_PARAGRAPH, KIND_SECTION, KIND_HEADER, KIND_FOOTER, KIND_DOCUMENT)

#: 预览书签：``_bc<序号>a`` 在区间起点前、``_bc<序号>b`` 在区间终点后。下划线开头，Word 把它当隐藏书签。
BOOKMARK_PREFIX = "_bc"
#: 批注文档的格式版本：批注做法变了就改文件名，旧格式的缓存自动作废、重新生成
ANNOTATION_FORMAT = 2
DEFAULT_MAX_PER_ITEM = 0  # 0 = 不限
DEFAULT_MAX_COMMENTS = 3000  # 0 = 不限
#: 锚点表里每个区间带的文字上限（字）：插件在 Word 里按这段文字找位置（Word 的查找框最多 255 个字符）
SPAN_TEXT_MAX = 120
#: 一份文档最多新放多少个定位书签（每处区间 2 个）。Word 的上限是 16,379 个，超了文档打不开。
MAX_BOOKMARKS = 15000

#: 批注落不到具体文字时写在批注末尾的说明
NOTE_WHOLE_UNLOCATED = "（未能定位到具体文字，按整段标注）"
#: 段落文字只按空白归一后才对得上、没法切 run 时
NOTE_WHOLE_UNVERIFIED = "（未能精确核对到具体文字，按整段标注）"
#: 区间边界落在切不开的 run 中间时
NOTE_WHOLE_RUN = "（边界落在切不开的文字块上，按整块标注）"


class AnnotateError(Exception):
    """生成 / 取批注文档失败。``status_code`` 是接口该回的状态码，``message`` 是给用户看的文案：

    409 检查还没完成（或已取消 / 失败）；404 没有可批注的内容；410 原文件或批注文件已不存在（归档下线）；
    422 原文档读不了；500 其它生成失败。
    """

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


# ---------------------------------------------------------------------------
# 批注计划（纯函数）：每处问题锚到哪一段（节）、圈住哪些区间
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlannedRecord:
    """一条违规记录，连同它所属的检查项（都是纯字典，不碰会话）。"""

    item: Mapping[str, Any]
    record: Mapping[str, Any]


class Anchor:
    """一处问题的锚点：落在文档的什么地方、圈住哪几个区间。

    ``spans`` 是段内字符区间 ``[start, end)``（按文档模型的段落文本计；``start == end`` 是零长度标记，
    如空段落、节首）。生成过程中补上 ``placed``（区间落到哪些 run 上）、书签名和批注 id。
    """

    def __init__(self, kind: str, *, violation_id: str, item: Mapping[str, Any], record: Mapping[str, Any], story: str,
                 anchor_paragraph: Optional[int], section_index: Optional[int] = None, paragraph_index: Optional[int] = None,
                 spans: Optional[list] = None) -> None:
        self.kind = kind
        self.violation_id = violation_id
        self.item = item
        self.record = record
        self.story = story
        self.paragraph_index = paragraph_index  # 正文段序号（正文里的记录才有；插件跳转用）
        self.anchor_paragraph = anchor_paragraph  # 挂在哪一段正文上（问题树按它排序）
        self.section_index = section_index
        self.spans: list[tuple[int, int]] = list(spans or [])
        self.precise = True
        self.wants_comment = True  # 因上限不加批注时为 False（书签照放）
        self.placed: list = []  # [PlacedSpan]
        self.bookmarks: list[tuple[str, str]] = []  # 每个区间一对书签：[(起点书签名, 终点书签名), …]
        self.texts: list[str] = []  # 每个区间圈住的文字（去掉记号字符；插件跳转按它找）
        self.comment_ids: list[int] = []
        self.note = ""

    def manifest(self) -> dict:
        """锚点表里的一条（页面预览用）。"""
        return {
            "violation_id": self.violation_id,
            "kind": self.kind,
            "story": self.story,
            "paragraph_index": self.paragraph_index,
            "anchor_paragraph": self.anchor_paragraph,
            "section_index": self.section_index,
            "precise": self.precise,
            "comments": len(self.comment_ids),
            "spans": [
                {"start": start, "end": end, "text": self.texts[number] if number < len(self.texts) else ""}
                for number, (start, end) in enumerate(self.bookmarks)
            ],
        }


class AnnotationPlan:
    """批注计划（纯函数 :func:`plan_annotations` 的输出）。"""

    def __init__(self) -> None:
        #: 正文段序号 → 挂在这一段上的锚点（文字 / 整段 / 节首 / 文档级）
        self.paragraphs: dict[int, list[Anchor]] = {}
        #: 页眉 / 页脚部件里的锚点
        self.header_footer: list[Anchor] = []
        #: 定不了位的（文本框、不认识的故事）
        self.unlocated: list[PlannedRecord] = []
        #: 不通过的检查项（方案顺序）
        self.failed_items: list[Mapping[str, Any]] = []
        #: 需人工确认的检查项（方案顺序）
        self.needs_confirmation: list[Mapping[str, Any]] = []


def _position_key(record: Mapping[str, Any]) -> tuple:
    """违规记录的文档位置（与报告接口同一口径：段序号 → 字符偏移 → 节序号，没有位置的排最后）。"""
    paragraph = record.get("paragraph_index")
    start = record.get("char_start")
    section = record.get("section_index")
    return (
        0 if paragraph is not None else 1, paragraph if paragraph is not None else 0,
        0 if start is not None else 1, start if start is not None else 0,
        0 if section is not None else 1, section if section is not None else 0,
        str(record.get("id") or ""),
    )


def _sub_spans(record: Mapping[str, Any]) -> list[tuple[int, int]]:
    """记录里逐处的区间（``actual_value`` 里每个取值的 ``spans``），并进记录自己的 ``[char_start, char_end)``。

    引擎「一段一条、每处都报」：``char_start`` / ``char_end`` 是覆盖本段全部违规文字的范围，逐处区间在
    ``actual_value`` 里（如 ``[{"font": "黑体", "chars": 3, "spans": [[2, 5], [9, 9]]}]``）。取不到逐处区间
    （或区间都落在范围外）就用整个范围。重叠或相邻的区间并成一个。
    """
    start, end = record.get("char_start"), record.get("char_end")
    if not isinstance(start, int) or not isinstance(end, int) or start >= end:
        return []
    found: list[tuple[int, int]] = []

    def take(entry: Any) -> None:
        if not isinstance(entry, Mapping):
            return
        spans = entry.get("spans")
        if isinstance(spans, list):
            for span in spans:
                if isinstance(span, (list, tuple)) and len(span) == 2 and all(isinstance(value, int) for value in span):
                    if span[0] < span[1]:
                        found.append((max(start, span[0]), min(end, span[1])))
        elif isinstance(entry.get("char_start"), int) and isinstance(entry.get("char_end"), int):
            if entry["char_start"] < entry["char_end"]:
                found.append((max(start, entry["char_start"]), min(end, entry["char_end"])))

    value = record.get("actual_value")
    if isinstance(value, list):
        for entry in value:
            take(entry)
    elif isinstance(value, Mapping):
        take(value)
        for entry in value.values():
            if isinstance(entry, list):
                for one in entry:
                    take(one)
            else:
                take(entry)
    merged: list[tuple[int, int]] = []
    for begin, finish in sorted(span for span in found if span[0] < span[1]):
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], finish))
        else:
            merged.append((begin, finish))
    return merged or [(max(0, start), max(0, end))]


def plan_annotations(
    item_results: Iterable[Mapping[str, Any]],
    violations: Iterable[Mapping[str, Any]],
    *,
    length_of: Optional[Callable[[int], int]] = None,
    section_start: Optional[Callable[[int], Optional[int]]] = None,
) -> AnnotationPlan:
    """逐项结果 + 违规记录 → 每处问题锚到哪一段（节）、圈住哪些区间；哪些定不了位。

    ``length_of(段序号)`` 给文档模型里这一段的文字长度（不给就按记录自己的偏移）；``section_start(节序号)``
    给这一节的第 1 段（不给就挂到第 1 段）。
    """
    items = list(item_results)
    order = {str(item.get("id")): number for number, item in enumerate(items)}
    plan = AnnotationPlan()
    for item in items:
        status = item.get("status")
        if status == FAILED:
            plan.failed_items.append(item)
        elif status == NEEDS_CONFIRMATION:
            plan.needs_confirmation.append(item)
    by_item: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for record in violations:
        by_item[str(record.get("item_result_id"))].append(record)

    def first_paragraph(section: Any) -> Optional[int]:
        if not isinstance(section, int):
            return None
        where = section_start(section) if section_start is not None else None
        return int(where) if where else None

    for item_id, records in by_item.items():
        records.sort(key=_position_key)
        item = items[order[item_id]] if item_id in order else {}
        for record in records:
            story = str(record.get("story") or MAIN_STORY)
            paragraph = record.get("paragraph_index")
            section = record.get("section_index")
            common = {
                "violation_id": str(record.get("id") or ""), "item": item, "record": record, "story": story,
                "section_index": section if isinstance(section, int) else None,
            }
            anchor: Optional[Anchor] = None
            if story == MAIN_STORY and isinstance(paragraph, int) and paragraph > 0:
                length = int(length_of(paragraph)) if length_of is not None else None
                if record.get("char_start") is None:
                    kind, spans = KIND_PARAGRAPH, [(0, length)] if length else [(0, 0)]
                else:
                    kind, spans = KIND_TEXT, _sub_spans(record)
                    if length is not None:
                        spans = [(max(0, begin), min(length, finish)) for begin, finish in spans]
                        spans = [(begin, finish) for begin, finish in spans if begin < finish]
                    spans = spans or [(0, 0)]
                anchor = Anchor(kind, paragraph_index=int(paragraph), anchor_paragraph=int(paragraph), spans=spans, **common)
            elif story.startswith(("header-", "footer-")):
                anchor = Anchor(KIND_HEADER if story.startswith("header-") else KIND_FOOTER,
                                anchor_paragraph=first_paragraph(section) or 1, **common)
            elif isinstance(paragraph, int) and paragraph > 0:
                anchor = None  # 文本框等其它故事里的段落：现在定位不到
            else:
                kind = KIND_SECTION if common["section_index"] is not None else KIND_DOCUMENT
                where = (first_paragraph(section) or 1) if kind == KIND_SECTION else 1
                anchor = Anchor(kind, anchor_paragraph=where, spans=[(0, 0)], **common)
            if anchor is None:
                plan.unlocated.append(PlannedRecord(item, record))
            elif anchor.kind in (KIND_HEADER, KIND_FOOTER):
                plan.header_footer.append(anchor)
            else:
                plan.paragraphs.setdefault(int(anchor.anchor_paragraph or 1), []).append(anchor)
    return plan


# ---------------------------------------------------------------------------
# 批注文字
# ---------------------------------------------------------------------------


def _item_label(item: Mapping[str, Any]) -> str:
    label = str(item.get("label") or "").strip()
    if label:
        return label
    group = str(item.get("group_label") or item.get("group_key") or "").strip()
    key = str(item.get("item_key") or "").strip()
    return "%s·%s" % (group, key) if group else key


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def comment_text(anchor: "Anchor") -> str:
    """一处问题的批注：开头（标明是本节页面设置 / 文档级还是正文）+ 检测项名 + 要求 → 实际。

    检查项不分等级（每一条都是废标项），批注里不写等级。取不到要求 / 实际展示串时用记录自带的说明。
    """
    item, record = anchor.item, anchor.record
    prefix = {KIND_SECTION: SECTION_PREFIX, KIND_DOCUMENT: DOCUMENT_PREFIX}.get(anchor.kind, PARAGRAPH_PREFIX)
    lines = [prefix + _item_label(item)]
    expected = str(item.get("expected_display") or "").strip()
    if not expected:
        raw = str(item.get("raw") or "").strip()
        expected = raw if len(raw) <= 60 else raw[:60] + "…"
    actual = str(record.get("actual_display") or "").strip()
    if expected:
        lines.append("要求 " + _clip(expected, 200))
    if actual:
        lines.append("实际 " + _clip(actual, 300))
    detail = str(record.get("detail") or "").strip()
    if detail and not (expected and actual):
        lines.append(_clip(detail, 300))
    if anchor.note:
        lines.append(anchor.note)
    return "\n".join(lines)


def count_comments_in_file(path: Any) -> int:
    """数一份 docx 里有几条批注（只读 ``word/comments.xml``，不打开整份文档）；没有批注部件返回 0。"""
    import zipfile

    from lxml import etree

    with zipfile.ZipFile(os.fspath(path)) as archive:
        if "word/comments.xml" not in archive.namelist():
            return 0
        root = etree.fromstring(archive.read("word/comments.xml"))
    return sum(1 for element in root if isinstance(element.tag, str) and element.tag.endswith("}comment"))


def comment_count_or_zero(path: Any) -> int:
    """同上，但文件不是完整的 docx 时按 0 条算（不让读元数据这件事把整个请求变成 500）。"""
    import zipfile

    from lxml import etree

    try:
        return count_comments_in_file(path)
    except (zipfile.BadZipFile, OSError, etree.XMLSyntaxError):
        return 0
# ---------------------------------------------------------------------------
# 在 python-docx 的 XML 树里定位（python-docx 与文档模型包都是延迟导入）
# ---------------------------------------------------------------------------

_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_XML_WHITESPACE = " \t\r\n"


def _python_docx():
    """python-docx 的几个类；没装或版本太老（没有批注接口）时给出可读的错误。"""
    try:
        from docx.api import Document as open_document
        from docx.document import Document as DocumentClass
        from docx.text.paragraph import Paragraph
        from docx.text.run import Run
    except Exception as exc:  # pragma: no cover - 环境里装了才跑得到
        raise AnnotateError(500, "生成批注文档失败，请稍后重试") from exc
    if not hasattr(DocumentClass, "add_comment"):  # 批注接口 1.2.0 才有
        raise AnnotateError(500, "生成批注文档失败，请稍后重试")
    return SimpleNamespace(open=open_document, Paragraph=Paragraph, Run=Run)


def _xml_kit():
    """文档模型包里的标签与遍历小工具（只读它的接口，不改它）。"""
    from backend.services.blind_check_docx.blocks import cells_of, rows_of
    from backend.services.blind_check_docx.drawings import choose_alternate_content
    from backend.services.blind_check_docx.model import MARKER_CHARS
    from backend.services.blind_check_docx.xmlutil import (
        MC_ALTERNATE_CONTENT, M_OMATH, M_OMATHPARA, M_T, W_P, W_SECTPR, W_TBL, first_child, w,
    )

    return SimpleNamespace(
        w=w, W_P=W_P, W_TBL=W_TBL, W_SECTPR=W_SECTPR, MC_ALTERNATE_CONTENT=MC_ALTERNATE_CONTENT, M_OMATH=M_OMATH,
        M_OMATHPARA=M_OMATHPARA, M_T=M_T, first_child=first_child, rows_of=rows_of, cells_of=cells_of,
        choose_alternate_content=choose_alternate_content, MARKER_CHARS=MARKER_CHARS,
    )


def iter_body_paragraphs(body: Any, kit: Any) -> list:
    """正文段落元素，按文档模型的段序号口径排（第 N 个 = 第 N 段）。

    遍历规则照 ``blind_check_docx.blocks.BlockWalker._walk_blocks``：``w:p`` 计数；表格按行、按格下钻（嵌套表格
    照常）；内容控件与修订容器下钻；``mc:AlternateContent`` 取模型认可的那一枝；块级公式算一段；书签、批注范围
    端点、节属性等跳过；不认识的块级元素下钻。
    """
    w, first_child = kit.w, kit.first_child
    wrappers = {w("sdt"): w("sdtContent"), w("sdtContent"): None, w("customXml"): None, w("smartTag"): None}
    revisions = {w("ins"), w("del"), w("moveFrom"), w("moveTo")}
    skip = {
        kit.W_SECTPR, w("sectPrChange"), w("bookmarkStart"), w("bookmarkEnd"), w("proofErr"), w("permStart"),
        w("permEnd"), w("tcPr"), w("tblPr"), w("tblPrEx"), w("tblGrid"), w("commentRangeStart"), w("commentRangeEnd"),
        w("altChunk"),
    }

    def walk(container: Any):
        for el in container:
            tag = el.tag
            if tag == kit.W_P:
                yield el
            elif tag == kit.W_TBL:
                for row, _revision in kit.rows_of(el):
                    for cell in kit.cells_of(row):
                        yield from walk(cell)
            elif tag in wrappers:
                target = wrappers[tag]
                inner = first_child(el, target) if target is not None else el
                if inner is not None:
                    yield from walk(inner)
            elif tag in revisions:
                yield from walk(el)
            elif tag == kit.MC_ALTERNATE_CONTENT:
                branch = kit.choose_alternate_content(el)
                if branch is not None:
                    yield from walk(branch)
            elif tag in skip:
                continue
            elif tag == kit.M_OMATHPARA or tag == kit.M_OMATH:
                yield el  # 独占一段的公式在 Word 里也是一个段落
            elif len(el):
                yield from walk(el)

    return list(walk(body))


def _text_of_t(element: Any) -> str:
    """``w:t`` 的文字：没声明 xml:space="preserve" 的，首尾空白按 Word 的做法去掉（同文档模型）。"""
    text = element.text or ""
    if text and element.get(_XML_SPACE) != "preserve":
        text = text.strip(_XML_WHITESPACE)
    return text


def _sym_char(element: Any, kit: Any) -> str:
    """``w:sym`` 指向的字符（同文档模型 ``_sym_code``：十六进制码，超出范围的不算）。"""
    try:
        code = int((element.get(kit.w("char")) or "").strip(), 16)
    except ValueError:
        return ""
    return chr(code) if 0 <= code <= 0x10FFFF else ""


def _text_of_run(run: Any, kit: Any) -> str:
    """一个 ``w:r`` 的文字：``w:t`` / ``w:delText`` 的文字 + ``w:sym`` 指向的字符（不含制表符、换行等记号）。"""
    w = kit.w
    parts: list[str] = []
    for child in run:
        if child.tag == w("t") or child.tag == w("delText"):
            parts.append(_text_of_t(child))
        elif child.tag == w("sym"):
            parts.append(_sym_char(child, kit))
    return "".join(parts)


def _plain(text: str, kit: Any) -> str:
    """文档模型 run 的文字去掉记号字符后剩下的文字。"""
    return "".join(ch for ch in (text or "") if ch not in kit.MARKER_CHARS and ch not in "\u2011\u00ad")


def visible_text_of(paragraph: Any, kit: Any) -> str:
    """python-docx 树里这一段的可见文字，口径同文档模型的 ``Paragraph.visible_text``（简化实现，用来核对段序号）：
    ``w:t`` 的文字 + 公式文字 + 连字符 / 符号字符；修订删除的、拼音注音里的不算。"""
    w = kit.w
    wt, wr = w("t"), w("r")
    skipped = (w("del"), w("moveFrom"), w("rt"))
    parts: list[str] = []
    for element in paragraph.iter():
        tag = element.tag
        if tag == wt:
            parent = element.getparent()
            if parent is not None and parent.tag == wr and not any(a.tag in skipped for a in parent.iterancestors()):
                parts.append(_text_of_t(element))
        elif tag == kit.M_T:
            parts.append(element.text or "")
        elif tag == w("noBreakHyphen"):
            parts.append("\u2011")
        elif tag == w("softHyphen"):
            parts.append("\u00ad")
        elif tag == w("sym"):
            parts.append(_sym_char(element, kit))
    return "".join(parts)


def align_runs(paragraph: Any, model_runs: Any, kit: Any) -> Optional[list]:
    """文档模型这一段的 run 与 XML 里的 ``w:r`` 按文字逐个对齐，直接把模型给的字符偏移贴到 XML 的 run 上。

    返回 ``[(w:r, char_start, char_end), …]``（文档顺序；只有带文字的 run）。有任何一处对不上就返回 None
    （公式、拼音指南、符号这类模型另有处理的内容——此时只能按整段批注）。
    """
    w = kit.w
    text_runs = [run for run in model_runs if _plain(run.text, kit)]
    aligned: list = []
    position = 0
    for element in paragraph.iter(w("r")):
        text = _text_of_run(element, kit)
        if not text:
            continue
        if position >= len(text_runs) or _plain(text_runs[position].text, kit) != text:
            return None
        aligned.append((element, text_runs[position].char_start, text_runs[position].char_end))
        position += 1
    return aligned if position == len(text_runs) else None


# ---------------------------------------------------------------------------
# 加批注
# ---------------------------------------------------------------------------


def _split_text_run(run: Any, offset: int, kit: Any) -> Optional[Any]:
    """把只有一个 ``w:t`` 的文字 run 在第 ``offset`` 个字符处切成两个（右半边照抄格式），返回右半边。

    切不了（run 里还有别的元素，或位置不在文字中间）返回 None，调用方就按整个 run 锚。
    没声明 xml:space="preserve" 的 ``w:t``，首尾空白 Word 本来就不显示、文档模型也不计——切开后直接去掉，
    不让它因为加了 preserve 反而显示出来。
    """
    w = kit.w
    texts = [child for child in run if child.tag == w("t")]
    if len(texts) != 1 or any(child.tag not in (w("rPr"), w("t")) for child in run):
        return None
    text = texts[0]
    raw = text.text or ""
    core = raw if text.get(_XML_SPACE) == "preserve" else raw.strip(_XML_WHITESPACE)
    if not 0 < offset < len(core):  # 文档模型的偏移不含被去掉的首尾空白
        return None
    right = run.makeelement(w("r"), {})
    properties = next((child for child in run if child.tag == w("rPr")), None)
    if properties is not None:
        right.append(copy.deepcopy(properties))
    tail = run.makeelement(w("t"), {_XML_SPACE: "preserve"})
    tail.text = core[offset:]
    right.append(tail)
    text.text = core[:offset]
    text.set(_XML_SPACE, "preserve")
    run.addnext(right)
    return right

def _ensure_runs(paragraph: Any, kit: Any) -> list:
    runs = list(paragraph.iter(kit.w("r")))
    if not runs:  # 空段落：补一个空 run 只为挂批注，不改显示
        run = paragraph.makeelement(kit.w("r"), {})
        paragraph.append(run)
        runs = [run]
    return runs


def _anchorable_runs(paragraph: Any, kit: Any) -> list:
    """可以当批注范围端点的 run：去掉批注引用 run（每条批注都会在自己的范围后面放一个）。

    后加的批注如果以别的批注的引用 run 收尾，范围就会交叉；只用正文自己的 run 当端点，后加的范围要么包住、
    要么落在先加的范围里面。
    """
    reference = kit.w("commentReference")
    runs = [run for run in _ensure_runs(paragraph, kit) if reference not in [child.tag for child in run]]
    return runs or _ensure_runs(paragraph, kit)


def _add_comment(document: Any, paragraph: Any, first: Any, last: Any, text: str, docx: Any, kit: Any, author: str) -> Any:
    if first is None:  # 整段：第一个 run 到最后一个 run（整段没有 run 时补一个空 run）
        runs = _anchorable_runs(paragraph, kit)
        first, last = runs[0], runs[-1]
    proxy = docx.Paragraph(paragraph, document)
    first_run = docx.Run(first, proxy)
    last_run = first_run if last is first else docx.Run(last, proxy)
    return document.add_comment(runs=[first_run, last_run], text=text, author=author, initials="")


def _move_range_end_after(new_id: int, other_id: int, ends: dict, kit: Any) -> None:
    """把批注 ``new_id`` 的终点标记（连同它的引用 run）挪到批注 ``other_id`` 的终点之后。"""
    w = kit.w

    def is_reference(run: Any) -> bool:
        return run is not None and run.tag == w("r") and w("commentReference") in [child.tag for child in run]

    anchor = ends[other_id]
    reference = ends[new_id].getnext()
    if is_reference(anchor.getnext()):
        anchor = anchor.getnext()
    if is_reference(reference):
        anchor.addnext(reference)
    anchor.addnext(ends[new_id])


def _nest_comment_ranges(document: Any, added: set, kit: Any) -> set:
    """让本次加的批注范围与同一段里**原文档自带的**批注范围正确嵌套、互不交叉。

    本次加的范围之间按「外层先」的次序落标记、交叉的已事先切开，不会交叉；但原文档自带的批注范围可能与本次的
    只重叠一部分。python-docx 把范围的起点放在第一个 run 紧前、终点放在最后一个 run 紧后，两个范围就会交叉
    （先开始的先结束）。Word / WPS 对交叉的范围处理不可预期，所以加完后逐段检查，只动本次加的标记、不动原文档
    自带的：
    - 两条范围都在这一段里：把本次加的范围**扩大到包住**对方（起点挪到对方起点之前，或终点连同引用 run 挪到对方
      终点之后），本次批注圈住的文字一个不少；
    - 对方跨段落（终点在后面的段落 / 起点在前面的段落）：没法包住，本次加的范围改为**落在对方里面**
      （起点挪到对方起点之后，或对方终点之后）。

    返回被挪动过的批注 id（这些批注圈住的文字与违规范围不完全一致，锚点表里要如实标成不精确）。
    """
    w = kit.w
    start_tag, end_tag, reference_tag = w("commentRangeStart"), w("commentRangeEnd"), w("commentReference")
    adjusted: set = set()
    for paragraph in document.element.body.iter(kit.W_P):
        mine = [element for element in paragraph.iter(start_tag) if int(element.get(w("id"))) in added]
        if not mine:
            continue
        for _round in range(64):  # 每轮至少消掉一处交叉；段里的批注数有限，不会走满
            starts = {int(el.get(w("id"))): el for el in paragraph.iter(start_tag)}
            ends = {int(el.get(w("id"))): el for el in paragraph.iter(end_tag)}
            order = {el: number for number, el in enumerate(paragraph.iter())}
            moved = False
            for new_id in [cid for cid in starts if cid in added]:
                new_start, new_end = order[starts[new_id]], order[ends[new_id]]
                for other_id, other_start in starts.items():
                    if other_id == new_id:
                        continue
                    other_first = order[other_start]
                    if other_id in ends:  # 对方的范围整段都在这一段里
                        other_last = order[ends[other_id]]
                        if other_first < new_start < other_last < new_end:
                            other_start.addprevious(starts[new_id])  # 对方包住新范围的起点、新范围伸得更远：新范围改为包住对方
                            moved = True
                            adjusted.add(new_id)
                        elif new_start < other_first < new_end < other_last:
                            _move_range_end_after(new_id, other_id, ends, kit)  # 同理：新范围改为包住对方（终点挪到对方之后）
                            moved = True
                            adjusted.add(new_id)
                    elif new_start < other_first < new_end:  # 对方从这一段开始、延伸到后面的段落
                        other_start.addnext(starts[new_id])
                        moved = True
                        adjusted.add(new_id)
                    if moved:
                        break
                if not moved:
                    for other_id, other_end in ends.items():  # 对方从前面的段落延续过来、终点落在新范围里
                        if other_id in starts:
                            continue
                        anchor = other_end
                        nxt = anchor.getnext()
                        if nxt is not None and nxt.tag == w("r") and reference_tag in [child.tag for child in nxt]:
                            anchor = nxt
                        if new_start < order[anchor] < new_end:
                            anchor.addnext(starts[new_id])  # 新范围从对方终点之后开始
                            moved = True
                            adjusted.add(new_id)
                            break
                if moved:
                    break
            if not moved:
                break
    return adjusted


# ---------------------------------------------------------------------------
# 把区间落到具体的 run 上、放书签、加批注
# ---------------------------------------------------------------------------


def _split_at_boundaries(aligned: list, boundaries: Iterable[int], kit: Any) -> list:
    """在所有区间边界处把纯文字 run 切开，让边界都落在 run 的边上（切不开的 run 保持原样，按整块锚）。"""
    cuts = sorted(set(boundaries))
    result: list = []
    for element, start, end in aligned:
        current, offset = element, start
        for cut in cuts:
            if cut <= offset or cut >= end:
                continue
            right = _split_text_run(current, cut - offset, kit)
            if right is None:
                continue
            result.append((current, offset, cut))
            current, offset = right, cut
        result.append((current, offset, end))
    return result


@dataclass
class PlacedSpan:
    """一个区间落到了哪些 run 上：起点标记放在 ``first`` 之前、终点标记放在 ``last`` 之后。

    ``has_text`` 为假是零长度标记：``first`` 不为空就落在它之前（``first`` 为空且 ``at_start`` 为真 = 段首）；
    ``at_start`` 为假 = 段尾最后一个 run（``last``）之后。``precise`` 为假 = 边界落在切不开的 run 中间，
    圈住了整个 run。
    """

    start: int
    end: int
    first: Any = None
    last: Any = None
    has_text: bool = False
    at_start: bool = True
    precise: bool = True


def _resolve_spans(aligned: Optional[list], paragraph: Any, spans: list[tuple[int, int]], kit: Any) -> list:
    """每个区间 → 落到具体的 run 上（:class:`PlacedSpan`）。

    对齐结果为空（只按空白归一后文字才对得上）时锚到整段文字、标成不精确。
    """
    if aligned is None:
        whole = [run for run in _anchorable_runs(paragraph, kit) if _text_of_run(run, kit)]
        whole = whole or _anchorable_runs(paragraph, kit)
        return [PlacedSpan(start, end, whole[0], whole[-1], has_text=True, precise=False) for start, end in spans]
    placed: list[PlacedSpan] = []
    for start, end in spans:
        hits = [(run, begin, finish) for run, begin, finish in aligned if begin < end and finish > start]
        if hits:
            placed.append(PlacedSpan(start, end, hits[0][0], hits[-1][0], has_text=True,
                                     precise=hits[0][1] >= start and hits[-1][2] <= end))
            continue
        # 零长度：落在第一个结束位置超过起点的 run 之前；run 都在它前面就落在段尾
        following = next((run for run, _begin, finish in aligned if finish > start), None)
        if following is not None:
            placed.append(PlacedSpan(start, end, following, at_start=True))
        else:
            placed.append(PlacedSpan(start, end, None, aligned[-1][0] if aligned else None, at_start=not aligned))
    return placed


class _Unlocated(Exception):
    """这一段的文字与文档模型对不上：不加任何标记（宁可漏、不错段）。"""


def _locate_paragraph(element: Any, paragraph: Any, anchors: list, kit: Any) -> Optional[list]:
    """核对段落文字、对齐并在区间边界处切开 run，把每个锚点的区间落到 run 上（写进 ``anchor.placed``）。

    返回对齐后的 run 表 ``[(w:r, char_start, char_end), …]``（切开的也算）；文字只按空白归一后才对得上时
    返回 None。文字对不上抛 :class:`_Unlocated`。
    """
    shown = visible_text_of(element, kit)
    if " ".join(shown.split()) != " ".join(paragraph.visible_text.split()):
        raise _Unlocated()
    exact = shown == paragraph.visible_text
    aligned = align_runs(element, paragraph.runs, kit) if exact else None
    length = len(paragraph.text)
    boundaries: set[int] = set()
    for anchor in anchors:
        if anchor.kind in (KIND_SECTION, KIND_DOCUMENT):
            anchor.placed = [PlacedSpan(0, 0)]  # 节首 / 文首的零长度标记
            continue
        if anchor.kind == KIND_PARAGRAPH:
            spans = [(0, length)] if length else [(0, 0)]
        else:
            spans = []
            for start, end in anchor.spans:
                start, end = max(0, min(int(start), length)), max(0, min(int(end), length))
                spans.append((start, end) if start < end else (start, start))
            spans = spans or [(0, 0)]
            if aligned is None:  # 没法把偏移落到 run 上：按整段标
                spans, anchor.precise, anchor.note = [(0, length)] if length else [(0, 0)], False, NOTE_WHOLE_UNVERIFIED
        anchor.spans = spans
        boundaries.update(start for start, _end in spans)
        boundaries.update(end for _start, end in spans)
    if aligned is not None:
        aligned = _split_at_boundaries(aligned, boundaries, kit)
    for anchor in anchors:
        if anchor.kind in (KIND_SECTION, KIND_DOCUMENT):
            continue
        anchor.placed = _resolve_spans(aligned, element, anchor.spans, kit)
        # 区间圈住的文字（按模型偏移切；对不齐 run 而扩成整段的记整段）
        whole = anchor.kind == KIND_PARAGRAPH or aligned is None
        anchor.texts = [
            _visible_slice(paragraph, 0, length, kit) if whole else _visible_slice(paragraph, placed.start, placed.end, kit)
            for placed in anchor.placed
        ]
        if any(not span.precise for span in anchor.placed):
            anchor.precise, anchor.note = False, NOTE_WHOLE_RUN
    return aligned


def _visible_slice(paragraph: Any, start: int, end: int, kit: Any) -> str:
    """段落文本里 ``[start, end)`` 这段的文字，去掉记号字符（制表符、换行、图片等占位），截到 ``SPAN_TEXT_MAX``。"""
    source = paragraph.text
    if start >= end:
        return ""
    piece = "".join(ch for ch in source[start:end] if ch not in kit.MARKER_CHARS)
    return piece if len(piece) <= SPAN_TEXT_MAX else piece[:SPAN_TEXT_MAX]


def _insert_at_paragraph_start(paragraph: Any, element: Any, kit: Any) -> None:
    """把一个标记放进段落最前面（``w:pPr`` 必须是第一项，所以放在它后面）。"""
    properties = paragraph.find(kit.w("pPr"))
    if properties is not None:
        properties.addnext(element)
    else:
        paragraph.insert(0, element)


def _next_bookmark_id(body: Any, kit: Any) -> int:
    """现有书签里最大的 id + 1（书签 id 不能重，从这里往后编）。"""
    highest = 0
    for element in body.iter(kit.w("bookmarkStart")):
        try:
            highest = max(highest, int(element.get(kit.w("id"))) + 1)
        except (TypeError, ValueError):
            continue
    return highest


def _bookmark_elements(paragraph: Any, name: str, bookmark_id: int, kit: Any) -> tuple[Any, Any, Any, Any]:
    """造一个区间的两组书签元素（还没插进文档）：``a`` 是圈住区间的那一对，``b`` 是紧跟在区间终点的零长度标记。

    页面预览用的渲染器（docx-preview）只把 ``bookmarkStart`` 渲染成元素、不渲染 ``bookmarkEnd``：没有 ``b``
    这个标记，页面就不知道区间到哪儿结束。两组书签各占一个 id（每处区间 2 个书签）。
    """
    w = kit.w
    start = paragraph.makeelement(w("bookmarkStart"), {w("id"): str(bookmark_id), w("name"): name + "a"})
    end = paragraph.makeelement(w("bookmarkEnd"), {w("id"): str(bookmark_id)})
    marker = paragraph.makeelement(w("bookmarkStart"), {w("id"): str(bookmark_id + 1), w("name"): name + "b"})
    marker_end = paragraph.makeelement(w("bookmarkEnd"), {w("id"): str(bookmark_id + 1)})
    return start, end, marker, marker_end


def _insert_after(target: Any, elements: list) -> None:
    """把 ``elements`` 按次序插到 ``target`` 后面（逐个插：lxml 的 addnext 只挪这一个元素，不带着它后面的兄弟）。"""
    anchor = target
    for element in elements:
        anchor.addnext(element)
        anchor = element


def _place_bookmark(paragraph: Any, placed: PlacedSpan, name: str, bookmark_id: int, kit: Any) -> tuple[str, str]:
    """在一个区间两头放隐藏书签（``a`` 圈住区间、``b`` 标出终点），返回 ``(起点书签名, 终点书签名)``。"""
    start, end, marker, marker_end = _bookmark_elements(paragraph, name, bookmark_id, kit)
    if placed.first is not None:
        placed.first.addprevious(start)
    elif placed.at_start:
        _insert_at_paragraph_start(paragraph, start, kit)
    else:
        placed.last.addnext(start)
    _insert_after(placed.last if placed.has_text else start, [end, marker, marker_end])
    return name + "a", name + "b"


def _laminar(spans: Iterable[tuple[int, int, Any]]) -> list[tuple[int, int, Any]]:
    """把一组区间切成互不交叉的区间，按「外层先、同起点长的先」的次序给出。

    后开的区间伸出了内层（已开且更长）区间的终点时，在内层区间的终点处切开，剩下的部分排到它结束后再处理——
    每一段都是原区间的一部分，合起来一点不少。Word 的批注范围必须正确嵌套，落标记时按这个次序就行。
    """
    queue = deque(sorted((span for span in spans if span[0] < span[1]), key=lambda span: (span[0], -span[1], span[2])))
    stack: list[tuple[int, int, Any]] = []
    out: list[tuple[int, int, Any]] = []
    while queue:
        start, end, key = queue.popleft()
        while stack and stack[-1][1] <= start:
            stack.pop()
        if stack and stack[-1][1] < end:
            queue.appendleft((stack[-1][1], end, key))
            end = stack[-1][1]
        stack.append((start, end, key))
        out.append((start, end, key))
    return out


class _State:
    """生成过程中公用的计数：书签 id、批注数量上限。"""

    def __init__(self, bookmark_id: int, *, max_per_item: int, max_comments: int) -> None:
        self.first_bookmark_id = bookmark_id
        self.bookmark_id = bookmark_id
        self.max_per_item = max(0, int(max_per_item))
        self.max_comments = max(0, int(max_comments))
        self.per_item: Counter = Counter()

    @property
    def bookmarks(self) -> int:
        '''已经放进去的书签个数（每处区间 2 个）。'''
        return self.bookmark_id - self.first_bookmark_id

    @property
    def spans(self) -> int:
        '''已经放好书签的区间数（书签对数）。'''
        return self.bookmarks // 2

    def next_bookmark(self) -> tuple[int, int] | None:
        '''给下一处区间分配书签：返回 ``(书签 id, 区间序号)``，书签名就是 ``_bc<区间序号>a`` / ``…b``。

        每处区间 2 个书签。Word 一份文档最多 16,379 个书签、超了打不开，所以有预算（:data:`MAX_BOOKMARKS`）；
        用完给 ``None``——那之后的区间只加批注，预览里标不出来。
        '''
        if self.bookmarks + 2 > MAX_BOOKMARKS:
            return None
        self.bookmark_id += 2
        return self.bookmark_id, (self.bookmark_id - self.first_bookmark_id) // 2

    def take_comment(self, anchor: "Anchor") -> bool:
        """这条问题还能不能加批注（整份文档 / 每个检测项的上限）。不能时把它记成「不加批注」。"""
        item_id = str(anchor.record.get("item_result_id"))
        if (self.max_per_item and self.per_item[item_id] >= self.max_per_item) or (
            self.max_comments and sum(self.per_item.values()) >= self.max_comments
        ):
            anchor.wants_comment = False
            return False
        self.per_item[item_id] += 1
        return True


def _comment_rank(anchor: "Anchor", index: int) -> tuple:
    """同一段里落批注的次序：节首 / 文档级（盖住整段）最先，其余按区间起点、长在前。"""
    if anchor.kind in (KIND_SECTION, KIND_DOCUMENT):
        return (0, -1, 0, index)
    first = anchor.placed[0] if anchor.placed else None
    return (1, first.start if first else 0, -(first.end - first.start) if first else 0, index)


def _annotate_paragraph(
    document: Any, element: Any, paragraph: Any, anchors: list, docx: Any, kit: Any, state: _State, author: str
) -> None:
    """在一个正文段上落锚点：核对并切开 run、放书签（每个区间一对），最后按嵌套次序加批注。"""
    aligned = _locate_paragraph(element, paragraph, anchors, kit)
    for anchor in anchors:
        for placed in anchor.placed:
            allotted = state.next_bookmark()
            if allotted is None:
                break
            bookmark_id, number = allotted
            anchor.bookmarks.append(
                _place_bookmark(element, placed, "%s%d" % (BOOKMARK_PREFIX, number), bookmark_id, kit)
            )
    ordered = sorted(enumerate(anchors), key=lambda pair: _comment_rank(pair[1], pair[0]))
    charged: set[int] = set()

    def budget(anchor: "Anchor") -> bool:
        """这条问题的批注额度：整份文档 / 每个检测项的上限按问题计，不按批注条数计。"""
        if id(anchor) in charged:
            return True
        if not anchor.wants_comment or not state.take_comment(anchor):
            return False
        charged.add(id(anchor))
        return True

    for _index, anchor in ordered:
        if anchor.kind in (KIND_SECTION, KIND_DOCUMENT) and budget(anchor):
            # 节首 / 文档级：批注盖住这一段的文字，先加（后面的都落在它里面）
            anchor.comment_ids.append(
                _add_comment(document, element, None, None, comment_text(anchor), docx, kit, author).comment_id
            )
    # 这一段里要圈住文字的区间——不同问题的放在一起——切成互不交叉的，外层先加：不同问题之间交叉的也在这里切开
    owners = {(index, number): anchor for index, anchor in ordered for number, _span in enumerate(anchor.placed)}
    pieces = [
        (span.start, span.end, (index, number))
        for index, anchor in ordered for number, span in enumerate(anchor.placed)
        if span.has_text and span.first is not None
    ]
    for start, end, key in _laminar(pieces):
        if not budget(owners[key]) or aligned is None:
            continue
        hits = [(run, begin, finish) for run, begin, finish in aligned if begin < end and finish > start]
        if hits:
            anchor = owners[key]
            anchor.comment_ids.append(
                _add_comment(document, element, hits[0][0], hits[-1][0], comment_text(anchor), docx, kit, author).comment_id
            )
    for _index, anchor in ordered:
        if anchor.kind in (KIND_SECTION, KIND_DOCUMENT):
            continue
        if aligned is not None and any(span.has_text and span.first is not None for span in anchor.placed):
            continue  # 圈住文字的：上面已经按区间加过
        if budget(anchor):  # 空段落上的问题、段里的一个点、对不齐 run 的整段
            anchor.comment_ids.append(_point_comment(document, element, anchor, docx, kit, author))


def _point_comment(document: Any, paragraph: Any, anchor: "Anchor", docx: Any, kit: Any, author: str) -> int:
    """落在「一个点」上的批注：批注范围里不含文字，起止标记与引用挨着放在这个位置上。

    零长度标记在某个 run 之前就放在它之前；在段尾就放在最后一个 run 之后；整段没有 run（空段落）时锚到补的空 run。
    """
    for placed in anchor.placed:
        if placed.first is not None or (not placed.at_start and placed.last is not None):
            comment = document.comments.add_comment(text=comment_text(anchor), author=author, initials="")
            w = kit.w
            comment_id = str(comment.comment_id)
            start = paragraph.makeelement(w("commentRangeStart"), {w("id"): comment_id})
            end = paragraph.makeelement(w("commentRangeEnd"), {w("id"): comment_id})
            reference = paragraph.makeelement(w("r"), {})
            reference.append(paragraph.makeelement(w("commentReference"), {w("id"): comment_id}))
            if placed.first is not None:
                for marker in (reference, end, start):
                    placed.first.addprevious(marker)
            else:
                placed.last.addnext(start)
                start.addnext(end)
                end.addnext(reference)
            return comment.comment_id
    return _add_comment(document, paragraph, None, None, comment_text(anchor), docx, kit, author).comment_id


def _header_footer_element(document: Any, story: str, part_name: Any) -> Optional[Any]:
    """``header-1`` / ``footer-2`` → 页眉页脚部件的根元素（``w:hdr`` / ``w:ftr``）。按记录里记的部件名找，
    找不到再按故事名里的序号猜（``header1.xml``）。"""
    from docx.opc.constants import RELATIONSHIP_TYPE as RT

    kind, _, number = story.partition("-")
    wanted = {"header": RT.HEADER, "footer": RT.FOOTER}.get(kind)
    if wanted is None:
        return None

    def stem(target: Any) -> str:
        return str(target or "").replace("\\", "/").rsplit("/", 1)[-1].lower()

    relations = [rel for rel in document.part.rels.values() if rel.reltype == wanted]
    if part_name:
        for rel in relations:
            if stem(rel.target_ref) == stem(part_name):
                return document.part.related_parts[rel.rId].element
    if number:
        for rel in relations:
            if stem(rel.target_ref) == "%s%s.xml" % (kind, number):
                return document.part.related_parts[rel.rId].element
    return document.part.related_parts[relations[0].rId].element if len(relations) == 1 else None


def _annotate_header_footer(document: Any, anchor: "Anchor", kit: Any, docx: Any, state: _State, author: str) -> bool:
    """页眉 / 页脚里的问题：书签与批注从该部件第一处文字的起点跨到最后一处文字的终点。部件找不到返回 False。"""
    value = anchor.record.get("actual_value")
    part_name = value.get("part") if isinstance(value, Mapping) else None
    root = _header_footer_element(document, anchor.story, part_name)
    if root is None:
        return False
    elements = iter_body_paragraphs(root, kit)
    if not elements:
        return False
    first = last = None  # (段落元素, 第一个 / 最后一个带文字的 run)
    for element in elements:
        runs = [run for run in element.iter(kit.w("r")) if _text_of_run(run, kit)]
        if runs:
            if first is None:
                first = (element, runs[0])
            last = (element, runs[-1])
    if first is None:  # 部件里没有文字（只有图形等）：锚到第一段
        first = last = (elements[0], None)
    allotted = state.next_bookmark()  # 书签预算用完时只加批注，预览里标不出来
    if allotted is not None:
        bookmark_id, number = allotted
        name = "%s%d" % (BOOKMARK_PREFIX, number)
        start, end, marker, marker_end = _bookmark_elements(first[0], name, bookmark_id, kit)
        if first[1] is not None:
            first[1].addprevious(start)
        else:
            _insert_at_paragraph_start(first[0], start, kit)
        _insert_after(last[1] if last[1] is not None else start, [end, marker, marker_end])
        anchor.bookmarks.append((name + "a", name + "b"))
    pieces: list[str] = []
    collecting = False
    for element in elements:
        for run in element.iter(kit.w("r")):
            if run is first[1]:
                collecting = True
            if collecting and _text_of_run(run, kit):
                pieces.append(_text_of_run(run, kit))
            if run is last[1]:
                collecting = False
    joined = "".join(pieces)
    anchor.texts = [joined[:SPAN_TEXT_MAX]]
    if not state.take_comment(anchor):
        return True
    if first[1] is None:  # 没有文字：在第一段补一个空 run 挂批注
        first = last = (first[0], _anchorable_runs(first[0], kit)[0])
    comment = document.add_comment(
        runs=[docx.Run(first[1], docx.Paragraph(first[0], document)), docx.Run(last[1], docx.Paragraph(last[0], document))],
        text=comment_text(anchor), author=author, initials="",
    )
    anchor.comment_ids.append(comment.comment_id)
    return True


# ---------------------------------------------------------------------------
# 生成
# ---------------------------------------------------------------------------


@dataclass
class AnnotateStats:
    """一次生成的结果（接口元数据从这取）。"""

    comment_count: int = 0  #: 批注总数
    located: int = 0  #: 定位到文档位置的问题数（放了书签的）
    annotated: int = 0  #: 其中加了批注的
    precise: int = 0  #: 精确锚到违规文字的
    whole_paragraph: int = 0  #: 按整段文字标的（段落格式类）
    section_level: int = 0  #: 挂在节首 / 文首的（页面设置、文档属性）
    header_footer: int = 0  #: 页眉页脚里的
    skipped_by_limit: int = 0  #: 因上限没加批注的（书签还在）
    unlocated: list = field(default_factory=list)  #: 没能定位的问题 id
    unstored: int = 0  #: 超过每项存储上限、没有明细的违规数
    paragraph_count: int = 0  #: 正文段数
    bookmark_count: int = 0  #: 书签对数
    generation_ms: int = 0  #: 生成耗时（毫秒）
    source_bytes: int = 0
    output_bytes: int = 0
    manifest: dict = field(default_factory=dict)  #: 锚点表（页面预览用）
    #: 生成时定好位的锚点对象（冒烟核对用；接口元数据只带 manifest）
    anchors: list = field(default_factory=list, repr=False)

    def as_dict(self) -> dict:
        data = dict(vars(self))
        data.pop("anchors", None)
        data.pop("manifest", None)
        data["unlocated"] = list(self.unlocated)
        return data


def make_manifest(
    anchors: Iterable["Anchor"], unlocated: Iterable[str], *, comment_count: int, unstored: int = 0
) -> dict:
    """锚点表（页面预览用）：按文档顺序排——文档级、节首、页眉页脚、段落，段内按区间起点。"""
    missing = list(unlocated)

    def order(anchor: "Anchor") -> tuple:
        rank = {KIND_DOCUMENT: 0, KIND_SECTION: 1, KIND_HEADER: 2, KIND_FOOTER: 3}.get(anchor.kind, 4)
        return (int(anchor.anchor_paragraph or 0), rank, anchor.placed[0].start if anchor.placed else 0, anchor.violation_id)

    entries = [anchor.manifest() for anchor in sorted(anchors, key=order)]
    return {
        "format": ANNOTATION_FORMAT,
        "comment_count": comment_count,
        "anchors": entries,
        "unlocated": missing,
        "counts": {
            "located": len(entries),
            "annotated": sum(1 for entry in entries if entry["comments"] > 0),
            "precise": sum(1 for entry in entries if entry["precise"] and entry["kind"] == KIND_TEXT),
            "whole_paragraph": sum(1 for entry in entries if entry["kind"] == KIND_PARAGRAPH),
            "section_level": sum(1 for entry in entries if entry["kind"] in (KIND_SECTION, KIND_DOCUMENT)),
            "header_footer": sum(1 for entry in entries if entry["kind"] in (KIND_HEADER, KIND_FOOTER)),
            "skipped_by_limit": sum(1 for entry in entries if entry["comments"] == 0),
            "unlocated": len(missing),
            "unstored": unstored,
        },
    }


def write_manifest(manifest: dict, path: Any) -> None:
    """锚点表落盘（先写临时文件再改名：目标路径上要么没有、要么是完整的）。"""
    target = os.fspath(path)
    temporary = "%s.tmp-%s" % (target, os.getpid())
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, target)


def build_annotated_document(
    source_path: Any,
    output_path: Any,
    item_results: Iterable[Mapping[str, Any]],
    violations: Iterable[Mapping[str, Any]],
    *,
    max_per_item: int = DEFAULT_MAX_PER_ITEM,
    max_comments: int = DEFAULT_MAX_COMMENTS,
    author: str = AUTHOR,
    manifest_path: Any = None,
) -> AnnotateStats:
    """读原 docx、按问题逐处加书签与批注、写到 ``output_path``。**原文件只读**。纯同步（CPU 活），接口里放线程池跑。

    - 段序号 → python-docx 树里的段落：同文档模型的遍历规则（:func:`iter_body_paragraphs`）；
    - 再用文档模型（``load_docx``）核对该段文字：对不上就不标（宁可漏、不错段）；
    - 字符偏移：模型 run 与 XML run 按文字对齐（:func:`align_runs`），在区间边界处切开 run，圈到具体的字。
    没有任何违规记录抛 ``AnnotateError(404)``；原文件读不了抛 ``AnnotateError(422)``。
    ``manifest_path`` 给了就把锚点表写成 JSON（页面预览用）。
    """
    started = time.perf_counter()
    items = [dict(one) for one in item_results]
    records = [dict(one) for one in violations]
    if not records:
        raise AnnotateError(404, "检查没有发现可批注的问题")
    docx = _python_docx()
    kit = _xml_kit()
    from backend.services.blind_check_docx import DocxLoadError, load_docx

    source = os.fspath(source_path)
    try:
        document = docx.open(source)
    except Exception as exc:
        raise AnnotateError(422, "待检文档无法读取，不能生成批注文档") from exc
    try:
        model = load_docx(source)
    except DocxLoadError as exc:
        raise AnnotateError(422, exc.message or "待检文档无法读取，不能生成批注文档") from exc
    elements = iter_body_paragraphs(document.element.body, kit)
    if not elements or not model.paragraphs:
        raise AnnotateError(404, "待检文档里没有可以加批注的段落")
    plan = plan_annotations(
        items, records,
        length_of=lambda index: len(model.paragraph(index).text),
        section_start=lambda index: next((one.start_paragraph for one in model.sections if one.index == index), None),
    )
    stats = AnnotateStats(
        paragraph_count=len(elements), source_bytes=os.path.getsize(source),
        unlocated=[str(planned.record.get("id") or "") for planned in plan.unlocated],
    )
    state = _State(_next_bookmark_id(document.element.body, kit), max_per_item=max_per_item, max_comments=max_comments)
    anchors: list[Anchor] = []
    for index in sorted(plan.paragraphs):
        here = plan.paragraphs[index]
        try:
            if index > len(elements) or index > len(model.paragraphs) or elements[index - 1].tag != kit.W_P:
                raise _Unlocated()
            _annotate_paragraph(document, elements[index - 1], model.paragraph(index), here, docx, kit, state, author)
        except _Unlocated:
            stats.unlocated.extend(anchor.violation_id for anchor in here)  # 连文字都对不上：不加任何标记
            continue
        anchors.extend(here)
    for anchor in plan.header_footer:
        if _annotate_header_footer(document, anchor, kit, docx, state, author):
            anchors.append(anchor)
        else:
            stats.unlocated.append(anchor.violation_id)
    added = {comment_id for anchor in anchors for comment_id in anchor.comment_ids}
    for comment_id in _nest_comment_ranges(document, added, kit):
        # 为了不与原文档自带的批注交叉而挪动过的：圈住的文字与违规范围不完全一致
        for anchor in anchors:
            if comment_id in anchor.comment_ids:
                anchor.precise, anchor.note = False, NOTE_WHOLE_RUN
    target = os.fspath(output_path)
    with open(target, "wb") as handle:
        document.save(handle)
        handle.flush()
        os.fsync(handle.fileno())
    stored: Counter = Counter(str(record.get("item_result_id")) for record in records)
    stats.unstored = sum(
        max(0, int(item.get("violation_count") or 0) - stored[str(item.get("id"))]) for item in plan.failed_items
    )
    stats.comment_count = len(added)
    stats.located = len(anchors)
    stats.annotated = sum(1 for anchor in anchors if anchor.comment_ids)
    stats.precise = sum(1 for anchor in anchors if anchor.precise and anchor.kind == KIND_TEXT)
    stats.whole_paragraph = sum(1 for anchor in anchors if anchor.kind == KIND_PARAGRAPH)
    stats.section_level = sum(1 for anchor in anchors if anchor.kind in (KIND_SECTION, KIND_DOCUMENT))
    stats.header_footer = sum(1 for anchor in anchors if anchor.kind in (KIND_HEADER, KIND_FOOTER))
    stats.skipped_by_limit = sum(1 for anchor in anchors if not anchor.wants_comment)
    stats.bookmark_count = state.spans
    stats.anchors = anchors
    stats.manifest = make_manifest(anchors, stats.unlocated, comment_count=stats.comment_count, unstored=stats.unstored)
    if manifest_path is not None:
        write_manifest(stats.manifest, manifest_path)
    stats.output_bytes = os.path.getsize(target)
    stats.generation_ms = int((time.perf_counter() - started) * 1000)
    return stats


# ---------------------------------------------------------------------------
# 读回核对（测试 / 冒烟用）
# ---------------------------------------------------------------------------


def read_annotations(path: Any) -> list:
    """读回一份 docx 里的批注（测试 / 冒烟核对用），正文在前、页眉页脚在后，各按锚点的先后：

    ``[{"id", "text", "part", "paragraph_index", "anchored_text"}, …]``——``part`` 是 ``main`` 或页眉页脚的
    部件名（``header1.xml``）；``paragraph_index`` 是锚点所在段的正文段序号（同文档模型口径，不在正文里为 None）；
    ``anchored_text`` 是批注范围圈住的文字。
    """
    docx = _python_docx()
    kit = _xml_kit()
    document = docx.open(os.fspath(path))
    body = document.element.body
    roots = [("main", body)]
    for rel in document.part.rels.values():
        target = str(rel.target_ref).rsplit("/", 1)[-1]
        if re.fullmatch(r"header[^/]*\.xml", target) or re.fullmatch(r"footer[^/]*\.xml", target):
            roots.append((target, document.part.related_parts[rel.rId].element))
    texts = {comment.comment_id: comment.text for comment in document.comments}
    w = kit.w
    start_tag, end_tag, text_tag = w("commentRangeStart"), w("commentRangeEnd"), w("t")
    found: dict = {}
    opened: dict = {}
    for part, root in roots:
        # lxml 的元素代理对象被回收后会被重新创建，不能拿 id() 当键：把代理都留在列表里、按对象本身查
        elements = iter_body_paragraphs(root, kit)
        number_of = {element: number for number, element in enumerate(elements, start=1)}
        for element in root.iter():
            tag = element.tag
            if tag == start_tag:
                comment_id = int(element.get(w("id")))
                ancestor = element
                while ancestor is not None and ancestor.tag != kit.W_P:
                    ancestor = ancestor.getparent()
                found[comment_id] = {
                    "id": comment_id, "text": texts.get(comment_id, ""), "part": part,
                    "paragraph_index": number_of.get(ancestor) if part == "main" else None, "anchored_text": "",
                }
                opened[comment_id] = []
            elif tag == end_tag:
                comment_id = int(element.get(w("id")))
                if comment_id in opened:
                    found[comment_id]["anchored_text"] = "".join(opened.pop(comment_id))
            elif tag == text_tag:
                for pieces in opened.values():
                    pieces.append(element.text or "")
    return list(found.values())


_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_text_roots(path: Any) -> list[tuple[str, Any]]:
    """一份 docx 里有文字的部件根元素：``[("main", <w:document>), ("header1.xml", <w:hdr>), …]``（读回核对用）。"""
    import zipfile

    from lxml import etree

    roots = []
    with zipfile.ZipFile(os.fspath(path)) as archive:
        names = ["word/document.xml"] + sorted(
            name for name in archive.namelist() if re.fullmatch(r"word/(header|footer)[^/]*\.xml", name)
        )
        for name in names:
            root = etree.fromstring(archive.read(name))
            roots.append(("main" if name == "word/document.xml" else name.rsplit("/", 1)[-1], root))
    return roots


def read_bookmarks(path: Any, prefix: str = BOOKMARK_PREFIX) -> dict:
    """读回预览书签圈住的文字（测试 / 冒烟核对用）：``{"_bc1a": {"text", "paragraph_index", "part"}, "_bc1b": 同一条, …}``。

    ``…a`` 是圈住区间的那一对，``…b`` 是紧跟在区间终点的零长度标记（页面预览靠它知道区间到哪儿结束）。

    ``paragraph_index`` 是起点所在段的正文段序号（不在正文里为 None）；``part`` 是 ``main`` 或页眉页脚的部件名。
    段序号按 ``w:p`` 在部件里的出现顺序数，只适合没有文本框 / 公式的构造文档。
    """
    result: dict = {}
    for part, root in _docx_text_roots(path):
        # lxml 的元素代理对象被回收后会被重新创建，不能拿 id() 当键：把代理都留在列表里、按对象本身查
        paragraphs = list(root.iter(_W_NS + "p"))
        number_of = {element: number for number, element in enumerate(paragraphs, start=1)}
        opened: dict[int, tuple[str, int, list]] = {}
        for element in root.iter():
            tag = element.tag
            if tag == _W_NS + "bookmarkStart":
                name = element.get(_W_NS + "name") or ""
                if not name.startswith(prefix):
                    continue
                ancestor = element
                while ancestor is not None and ancestor.tag != _W_NS + "p":
                    ancestor = ancestor.getparent()
                try:
                    opened[int(element.get(_W_NS + "id"))] = (name, number_of.get(ancestor) if part == "main" else None, [])
                except (TypeError, ValueError):
                    continue
            elif tag == _W_NS + "bookmarkEnd":
                try:
                    key = int(element.get(_W_NS + "id"))
                except (TypeError, ValueError):
                    continue
                if key in opened:
                    name, paragraph_index, pieces = opened.pop(key)
                    entry = {"text": "".join(pieces), "paragraph_index": paragraph_index, "part": part}
                    # 起点书签（…a）圈住区间；终点标记（…b）是紧跟其后的零长度书签，指同一条（不覆盖成空）
                    result.setdefault(name, entry)
                    result.setdefault(name[:-1] + "b", entry)
            elif tag == _W_NS + "t":
                for _name, _paragraph_index, pieces in opened.values():
                    pieces.append(element.text or "")
    return result


__all__ = [
    "ANNOTATION_FORMAT",
    "ANCHOR_KINDS",
    "AUTHOR",
    "AnnotateError",
    "AnnotateStats",
    "AnnotationPlan",
    "Anchor",
    "BOOKMARK_PREFIX",
    "DEFAULT_MAX_COMMENTS",
    "DEFAULT_MAX_PER_ITEM",
    "DOCUMENT_PREFIX",
    "DOCUMENT_STORY",
    "FAILED",
    "KIND_DOCUMENT",
    "KIND_FOOTER",
    "KIND_HEADER",
    "KIND_PARAGRAPH",
    "KIND_SECTION",
    "KIND_TEXT",
    "MAIN_STORY",
    "MAX_BOOKMARKS",
    "NEEDS_CONFIRMATION",
    "NOTE_WHOLE_RUN",
    "NOTE_WHOLE_UNLOCATED",
    "NOTE_WHOLE_UNVERIFIED",
    "PARAGRAPH_PREFIX",
    "PlacedSpan",
    "PlannedRecord",
    "SECTION_PREFIX",
    "align_runs",
    "build_annotated_document",
    "comment_count_or_zero",
    "comment_text",
    "count_comments_in_file",
    "iter_body_paragraphs",
    "make_manifest",
    "plan_annotations",
    "read_annotations",
    "read_bookmarks",
    "visible_text_of",
    "write_manifest",
]
