"""痕迹类检查（纯函数）：零宽 / 隐形字符、修订痕迹、水印、图片、电子签章、文档属性、批注、编制软件。

任务 18（doc/workspace/49 §4.10「痕迹类」）。每个检查函数的签名都是 ``(document, results, expected) -> CheckResult``，
要求的机器值都是开关（``True`` 才检查；开关为「否」由 runner 记未检查）。不依赖段落归类（``results`` 不用）。

记录的落法：

- **文档级问题**（文档属性、没有锚点的对象……）不指向具体段落：``paragraph_index`` / ``char_start`` / ``char_end`` /
  ``section_index`` 都是 None，``story="document"``，``location_label`` 写明对象（「文档属性 · 作者」「全文」），
  ``excerpt`` 放 offending 文本（作者名、找到的字符……），``detail`` 写说明。
- **逐处的问题**（零宽字符、修订、批注、图片）仍指向具体段落：正文里的按段序号定位（页眉页脚、文本框里的用
  ``story`` + 位置标签）；一段一条记录，``actual_value`` 里列出这一段的每一处。

「需人工确认」的来源：没有查出违规、但有判不准的对象（``undetermined``）：看不出是不是印章 / 签名图形的图片、
没有 ProgID 的 OLE 对象、页眉里贴着页面放、判不出用途的对象、文档属性里没有应用程序名。归不出类不等于合规。
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, Iterable, Optional

from backend.services.blind_check_docx.classify import ClassificationResults
from backend.services.blind_check_docx.model import MARKER_CHARS, DocxDocument, Paragraph
from backend.services.blind_check_docx.segments import build_segments

from backend.services.blind_check_engine.checks_page import effective_parts
from backend.services.blind_check_engine.scope import EXCERPT_MAX_CHARS, excerpt_of, location_of, story_name
from backend.services.blind_check_engine.types import (
    DETAIL_MAX_CHARS,
    DISPLAY_MAX_CHARS,
    LOCATION_MAX_CHARS,
    MAIN_STORY,
    CheckResult,
    Violation,
    clip,
)

#: 文档级记录的故事名（不指向任何段落）
DOCUMENT_STORY = "document"

#: 零宽 / 隐形字符：码点 → 名称（目录口径：U+200B、U+200C、U+FEFF 这类不占显示宽度、打印不可见的字符）
INVISIBLE_CHARS: dict[str, str] = {
    "\u00ad": "软连字符",
    "\u034f": "组合字素连接符",
    "\u061c": "阿拉伯字母标记",
    "\u115f": "谚文初声填充",
    "\u1160": "谚文中声填充",
    "\u17b4": "高棉文固有元音",
    "\u17b5": "高棉文固有元音",
    "\u180e": "蒙古文元音分隔符",
    "\u200b": "零宽空格",
    "\u200c": "零宽非连接符",
    "\u200d": "零宽连接符",
    "\u200e": "从左至右标记",
    "\u200f": "从右至左标记",
    "\u202a": "双向控制（从左至右嵌入）",
    "\u202b": "双向控制（从右至左嵌入）",
    "\u202c": "双向控制（弹出方向）",
    "\u202d": "双向控制（从左至右覆盖）",
    "\u202e": "双向控制（从右至左覆盖）",
    "\u2060": "单词连接符",
    "\u2061": "不可见运算符（函数应用）",
    "\u2062": "不可见运算符（乘）",
    "\u2063": "不可见运算符（加）",
    "\u2064": "不可见运算符（除）",
    "\u2066": "双向隔离（从左至右）",
    "\u2067": "双向隔离（从右至左）",
    "\u2068": "双向隔离（第一强字符）",
    "\u2069": "双向隔离（弹出）",
    "\u2800": "盲文空白图案",
    "\u3164": "谚文填充",
    "\ufeff": "零宽不换行空格（BOM）",
    "\uffa0": "半角谚文填充",
}

_INVISIBLE_EXTRA: list[tuple[int, int, str]] = [
    (0xE0001, 0xE0001, "语言标签字符"),
    (0xE0020, 0xE007F, "标签字符"),
]


def invisible_name(ch: str) -> Optional[str]:
    """一个字符是不是零宽 / 隐形字符；是就返回它的名称。段落文本里的记号字符（制表符、图形占位……）不算。"""
    if ch in MARKER_CHARS:
        return None
    name = INVISIBLE_CHARS.get(ch)
    if name is not None:
        return name
    code = ord(ch)
    for low, high, label in _INVISIBLE_EXTRA:
        if low <= code <= high:
            return "%s U+%04X" % (label, code)
    return None


def _switch(expected: Any, what: str) -> Optional[CheckResult]:
    """开关要求的校验：机器值不是布尔就落「暂不支持」。"""
    if expected is True or expected is False:
        return None
    return CheckResult(unsupported="%s要求的机器值应为开关（是 / 否），暂不支持这种要求写法" % what)


def document_violation(label: str, *, excerpt: str = "", actual_value: Any = None, actual_display: str = "", detail: str) -> Violation:
    """文档级记录：不指向任何段落，``location_label`` 写明对象。"""
    return Violation(
        story=DOCUMENT_STORY,
        location_label=clip(label, LOCATION_MAX_CHARS),
        excerpt=excerpt,
        actual_value=actual_value,
        actual_display=clip(actual_display, DISPLAY_MAX_CHARS),
        detail=clip(detail, DETAIL_MAX_CHARS),
    )


#: 要扫文字的故事：正文、文本框、页眉页脚、脚注尾注。批注文字不扫（批注本身由「不得出现批注」整条报）。
TEXT_STORIES: tuple[str, ...] = (MAIN_STORY, "textbox", "header", "footer", "footnote", "endnote")


def _story_violation(part_sections: dict, paragraph: Paragraph, **fields: Any) -> Violation:
    """指向一个段落的记录：正文段落按段序号；其它故事的段落没有段序号，用 ``story`` + 位置标签
    （页眉页脚带引用它的节序号）。"""
    if paragraph.story == MAIN_STORY:
        return Violation(
            paragraph_index=paragraph.index,
            story=MAIN_STORY,
            section_index=paragraph.section_index,
            location_label=location_of(paragraph),
            **fields,
        )
    sections = part_sections.get((paragraph.story, paragraph.part or ""), ())
    if paragraph.story == "textbox":
        story = story_name("textbox", "", paragraph.textbox_id or 0)
        section_index = None
    else:
        story = story_name(paragraph.story, paragraph.part or "", 1)
        section_index = min(sections) if sections else None
    return Violation(
        story=story,
        section_index=section_index,
        location_label=clip(_story_label(paragraph, sections), LOCATION_MAX_CHARS),
        **fields,
    )


def _story_label(paragraph: Paragraph, sections: Iterable[int]) -> str:
    """页眉页脚 / 文本框 / 脚注里一段的位置标签。"""
    names = {"header": "页眉", "footer": "页脚", "textbox": "文本框", "footnote": "脚注", "endnote": "尾注"}
    if paragraph.story == "textbox":
        return "第 %d 个文本框 · 第 %d 段" % (paragraph.textbox_id or 0, paragraph.index_in_story)
    label = "%s · 第 %d 段" % (names.get(paragraph.story, paragraph.story), paragraph.index_in_story)
    indexes = sorted(set(sections))
    if indexes:
        label += "（第 %s 节）" % "、".join(str(value + 1) for value in indexes)
    return label


def _part_sections(document: DocxDocument) -> dict[tuple[str, str], list[int]]:
    """(故事种类, 部件名) → 引用它的节序号（0 起）。"""
    uses, _unused = effective_parts(document)
    return {(use.kind, use.part.part): sorted(set(use.sections)) for use in uses}


def _ordered(counter: Counter) -> list[tuple[str, int]]:
    """按数量降序、并列按首次出现。"""
    return sorted(counter.items(), key=lambda pair: -pair[1])


def _listing(counter: Counter) -> str:
    return "、".join("%s×%d" % pair for pair in _ordered(counter))


def check_no_zero_width(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许零宽 / 隐形字符：全文（正文、表格内、文本框、页眉页脚、脚注尾注）的文字里不得有零宽 / 隐形字符，
    也不得有设成「隐藏文字」的文字（按有效格式判，样式带来的也算）。

    一段一条记录，``actual_value`` 里逐处列出（偏移、码点、名称）；``char_start`` / ``char_end`` 是覆盖本段全部
    零宽字符的范围（只有隐藏文字时为 None）。文档里一个字都没有时落「不适用」。
    """
    unsupported = _switch(expected, "零宽 / 隐形字符")
    if unsupported is not None:
        return unsupported
    part_sections = _part_sections(document)
    violations: list[Violation] = []
    scanned = 0  # 扫过的字符数
    kinds: Counter = Counter()
    for paragraph in document.iter_paragraphs(TEXT_STORIES):
        found: list[dict[str, Any]] = []
        for offset, ch in enumerate(paragraph.text):
            if ch in MARKER_CHARS:
                continue
            scanned += 1
            name = invisible_name(ch)
            if name is not None:
                found.append({"offset": offset, "char": "U+%04X" % ord(ch), "name": name})
        hidden_chars = 0
        for segment in build_segments(paragraph):
            if segment.run_props.hidden is True:
                hidden_chars += sum(1 for ch in segment.text if ch not in MARKER_CHARS)
        if hidden_chars:
            found.append({"name": "隐藏文字", "chars": hidden_chars})
        if not found:
            continue
        local: Counter = Counter()
        for item in found:
            local[item["name"]] += item.get("chars", 1)
        kinds.update(local)
        chars = [item for item in found if "offset" in item]
        violations.append(
            _story_violation(
                part_sections,
                paragraph,
                char_start=min(item["offset"] for item in chars) if chars else None,
                char_end=max(item["offset"] for item in chars) + 1 if chars else None,
                excerpt=_marked_excerpt(paragraph),
                actual_value=found,
                actual_display=_listing(local),
                detail="要求不允许零宽 / 隐形字符；本段有 %s" % _listing(local),
            )
        )
    if not scanned:
        return CheckResult(not_applicable_note="文档里没有文字，没有可检查的对象")
    summary = "全文 %d 个字符" % scanned
    if kinds:
        summary += "里有 %s" % _listing(kinds)
    else:
        summary += "，没有零宽 / 隐形字符"
    return CheckResult(violations=tuple(violations), actual_summary=summary)


def _marked_excerpt(paragraph: Paragraph) -> str:
    """原文摘录：零宽 / 隐形字符在摘录里写成〔U+200B〕，让人看得出它藏在哪。"""
    text = "".join(
        ch if ch in MARKER_CHARS or invisible_name(ch) is None else "〔U+%04X〕" % ord(ch) for ch in paragraph.visible_text
    )
    return clip(" ".join(text.split()), EXCERPT_MAX_CHARS)


# ---- 修订痕迹 -----------------------------------------------------------------------

#: 修订种类 → 中文名
REVISION_LABELS: dict[str, str] = {
    "ins": "插入", "del": "删除", "moveFrom": "移动（移出）", "moveTo": "移动（移入）",
    "rPrChange": "字符格式变更", "pPrChange": "段落格式变更", "tblPrChange": "表格属性变更", "tblGridChange": "表格网格变更",
    "tblPrExChange": "表格例外属性变更", "trPrChange": "表格行属性变更", "tcPrChange": "单元格属性变更",
    "sectPrChange": "节属性变更", "numberingChange": "编号变更",
    "cellIns": "单元格插入", "cellDel": "单元格删除", "cellMerge": "单元格合并",
}
_WHERE_LABELS: dict[str, str] = {
    "table": "全文 · 表格", "row": "全文 · 表格行", "cell": "全文 · 表格单元格", "section": "全文 · 节属性",
    "numbering": "全文 · 编号定义",
}


def _revision_label(kind: str) -> str:
    return REVISION_LABELS.get(kind, kind)


def check_no_revisions(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许有修订痕迹：文档里任何一处修订（插入 / 删除 / 移动、格式变更、单元格增删合并、节与编号的变更）都算。

    正文里的修订按段落归并（一段一条，``char_start`` / ``char_end`` 覆盖这一段里有文字位置的修订）；
    表格 / 节 / 编号级的修订与页眉页脚等其它故事里的修订不指向段落，按位置标签记录。
    """
    unsupported = _switch(expected, "修订痕迹")
    if unsupported is not None:
        return unsupported
    part_sections = _part_sections(document)
    groups: dict[tuple, list[Any]] = {}  # (故事, 部件, 段序号 或 位置) → 这一处位置的修订
    for revision in document.revisions.items:
        key = (revision.story, revision.part, revision.paragraph_index if revision.paragraph_index is not None else revision.where)
        groups.setdefault(key, []).append(revision)
    violations: list[Violation] = []
    kinds: Counter = Counter()
    authors: set[str] = set()
    for (_story, _part, place), items in groups.items():
        local: Counter = Counter(item.kind for item in items)
        kinds.update(local)
        authors.update(item.author for item in items if item.author)
        people = sorted({item.author for item in items if item.author})
        texts = [item.text for item in items if item.text]
        value = {
            "count": len(items), "kinds": {kind: local[kind] for kind in local}, "authors": people,
            "revisions": [
                {"kind": item.kind, "where": item.where, "author": item.author, "date": item.date, "text": item.text}
                for item in items
            ],
        }
        listing = "、".join("%s×%d" % (_revision_label(kind), local[kind]) for kind in local)
        detail = "要求不允许有修订痕迹；%s有 %d 处修订（%s）%s" % (
            "本段" if isinstance(place, int) else "这里", len(items), listing,
            "，修订人：%s" % "、".join(people) if people else "")
        first = items[0]
        if first.story == MAIN_STORY and isinstance(place, int) and 1 <= place <= len(document.paragraphs):
            paragraph = document.paragraph(place)
            spans = [(item.char_start, item.char_end) for item in items
                     if item.char_start is not None and item.char_end is not None]
            excerpt = excerpt_of(paragraph)
            deleted = paragraph.deleted_text
            violations.append(
                _story_violation(
                    part_sections, paragraph,
                    char_start=min(span[0] for span in spans) if spans else None,
                    char_end=max(span[1] for span in spans) if spans else None,
                    excerpt=clip("%s（被删除的文字：%s）" % (excerpt, deleted), EXCERPT_MAX_CHARS) if deleted else excerpt,
                    actual_value=value,
                    actual_display=listing,
                    detail=detail,
                )
            )
        elif first.story == MAIN_STORY:
            violations.append(document_violation(_WHERE_LABELS.get(str(place), "全文"), actual_value=value, actual_display=listing, detail=detail))
        else:
            sections = part_sections.get((first.story, first.part or ""), ())
            where = {"run": "文字", "mark": "段落标记", "block": "整段", "paragraph": "段落属性"}.get(str(place), str(place))
            violations.append(
                Violation(
                    story=story_name(first.story, first.part or "", 1),
                    section_index=min(sections) if sections else None,
                    location_label=clip("%s · %s上的修订" % (
                        {"header": "页眉", "footer": "页脚", "textbox": "文本框", "footnote": "脚注", "endnote": "尾注"}.get(
                            first.story, first.story), where), LOCATION_MAX_CHARS),
                    excerpt=clip(" / ".join(texts), EXCERPT_MAX_CHARS),
                    actual_value=value, actual_display=listing, detail=detail,
                )
            )
    notes: list[str] = []
    if document.settings.track_revisions is True:
        notes.append("文档的「修订」开关是开着的：之后编辑的内容会继续留下修订痕迹")
    if not document.revisions.items:
        summary = "没有修订痕迹"
    else:
        summary = "%d 处修订（%s）" % (
            len(document.revisions.items),
            "、".join("%s×%d" % (_revision_label(kind), kinds[kind]) for kind in kinds))
    return CheckResult(violations=tuple(violations), actual_summary=summary, notes=tuple(notes))


# ---- 批注 ---------------------------------------------------------------------------

_STORY_NAMES: dict[str, str] = {"header": "页眉", "footer": "页脚", "textbox": "文本框", "footnote": "脚注", "endnote": "尾注"}


def check_no_comments(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """不得出现批注：批注部件里的每条批注、以及正文 / 页眉页脚里有批注锚点却没有对应内容的批注标记，都算违规。

    批注锚在正文段落里的按段落定位（一条批注跨几段就是几条记录，``char_start`` / ``char_end`` 是被批注的文字
    范围，只有引用点时为 None）；锚在页眉页脚等其它故事里的按位置标签；批注部件里有内容但文档里没有锚点的
    记在「全文」。
    """
    unsupported = _switch(expected, "批注")
    if unsupported is not None:
        return unsupported
    part_sections = _part_sections(document)
    known = {comment.id for comment in document.comments.items}
    violations: list[Violation] = []
    authors: set[str] = set()

    def comment_value(comment: Any, anchor: Any = None) -> dict[str, Any]:
        value = {
            "comment_id": comment.id, "author": comment.author, "initials": comment.initials, "date": comment.date,
            "text": comment.text[:200],
        }
        if anchor is not None:
            value["anchor"] = {"story": anchor.story, "part": anchor.part, "char_start": anchor.char_start, "char_end": anchor.char_end}
        return value

    for comment in document.comments.items:
        if comment.author:
            authors.add(comment.author)
        shown = "「%s」" % " ".join(comment.text.split())[:80] if comment.text.strip() else "（空批注）"
        display = "批注%s（%s）" % (shown, comment.author or "作者未记录") if comment.author else "批注%s" % shown
        detail = "要求不得出现批注；这里有 1 条批注%s%s" % (
            "，批注人：%s" % comment.author if comment.author else "", "，内容：%s" % shown)
        if not comment.anchors:
            violations.append(document_violation(
                "全文 · 批注 id %d" % comment.id, excerpt=comment.text[:EXCERPT_MAX_CHARS],
                actual_value=comment_value(comment), actual_display=display, detail=detail + "（文档里找不到它的锚点）"))
        for anchor in comment.anchors:
            if anchor.story == MAIN_STORY and anchor.paragraph_index is not None and anchor.paragraph_index <= len(document.paragraphs):
                paragraph = document.paragraph(anchor.paragraph_index)
                violations.append(_story_violation(
                    part_sections, paragraph,
                    char_start=anchor.char_start, char_end=anchor.char_end,
                    excerpt=excerpt_of(paragraph),
                    actual_value=comment_value(comment, anchor), actual_display=display, detail=detail))
            else:
                sections = part_sections.get((anchor.story, anchor.part or ""), ())
                violations.append(Violation(
                    story=story_name(anchor.story, anchor.part or "", 1),
                    section_index=min(sections) if sections else None,
                    location_label=clip("%s · 批注锚点" % _STORY_NAMES.get(anchor.story, anchor.story), LOCATION_MAX_CHARS),
                    actual_value=comment_value(comment, anchor), actual_display=display, detail=detail))

    # 正文 / 页眉页脚里有批注范围或引用、批注部件里却没有这条批注（残留的批注标记）
    for paragraph in document.iter_paragraphs(TEXT_STORIES):
        orphans = sorted(set(paragraph.comment_ids) - known)
        if not orphans:
            continue
        label = "批注 id %s" % "、".join(str(value) for value in orphans)
        detail = "要求不得出现批注；本段有批注标记（%s），但批注部件里没有对应内容" % label
        value = {"comment_ids": orphans, "author": None, "text": None}
        violations.append(_story_violation(
            part_sections, paragraph, excerpt=excerpt_of(paragraph), actual_value=value,
            actual_display="残留的批注标记（%s）" % label, detail=detail))

    if not violations:
        summary = "没有批注"
    else:
        summary = "%d 条批注记录" % len(violations)
        if authors:
            summary += "，批注人：%s" % "、".join(sorted(authors))
    return CheckResult(violations=tuple(violations), actual_summary=summary)


# ---- 图形对象的定位与展示（水印 / 图片 / 电子签章共用）--------------------------------

#: 图形对象种类 → 中文名
OBJECT_LABELS: dict[str, str] = {
    "inline_picture": "行内图片", "anchored_picture": "浮动图片", "chart": "图表", "diagram": "图示",
    "picture_placeholder": "图片占位符", "ole_object": "OLE 嵌入对象", "shape": "形状", "text_box": "文本框",
    "word_art": "艺术字", "group": "组合", "other": "图形对象",
}
PICTURE_KINDS: tuple[str, ...] = ("inline_picture", "anchored_picture", "chart", "diagram", "picture_placeholder")


def _object_facts(obj: Any) -> dict[str, Any]:
    return {
        "kind": obj.kind, "kind_label": OBJECT_LABELS.get(obj.kind, obj.kind), "name": obj.name, "descr": obj.descr,
        "image_part": obj.image_part, "prog_id": obj.prog_id, "wrap_type": obj.wrap_type,
        "width_emu": obj.width_emu, "height_emu": obj.height_emu,
    }


def _object_title(obj: Any) -> str:
    """对象的名字：Word 给 OLE 对象的形状自动起的 ``_x0000_i1025`` 这类 id 不算名字。"""
    name = obj.name if obj.name and not obj.name.startswith("_x0000_") else None
    text = name or obj.descr
    return "「%s」" % text if text else "（未命名）"


def _object_violation(document: DocxDocument, part_sections: dict, obj: Any, **fields: Any) -> Violation:
    """指向一个图形对象的记录：正文里的按锚点段定位；页眉页脚里的用故事名 + 位置标签；都没有的记在「全文」。"""
    facts = _object_facts(obj)
    fields.setdefault("actual_value", facts)
    excerpt = fields.pop("excerpt", "")
    if obj.story == MAIN_STORY:
        if obj.paragraph_index is not None and obj.paragraph_index <= len(document.paragraphs):
            paragraph = document.paragraph(obj.paragraph_index)
            return _story_violation(
                part_sections, paragraph,
                char_start=obj.char_start if obj.inline else None, char_end=obj.char_start + 1 if obj.inline else None,
                excerpt=excerpt or excerpt_of(paragraph), **fields)
        return document_violation("全文 · %s%s" % (facts["kind_label"], _object_title(obj)), **fields)
    fields["excerpt"] = excerpt
    sections = part_sections.get((obj.story, obj.part or ""), ())
    where = _STORY_NAMES.get(obj.story, obj.story)
    place = "第 %d 段" % (obj.paragraph_index or 0) if obj.paragraph_index is not None else ""
    return Violation(
        story=story_name(obj.story, obj.part or "", 1),
        section_index=min(sections) if sections else None,
        location_label=clip("%s里的%s%s%s" % (where, facts["kind_label"], _object_title(obj), "（%s）" % place if place else ""),
                            LOCATION_MAX_CHARS),
        **fields)


def _page_relative_behind(obj: Any) -> bool:
    """浮动对象贴着页面定位、并且衬在文字下面——水印的典型放法。"""
    anchor = obj.anchor
    if anchor is None:
        return False
    page_relative = anchor.horizontal_relative == "page" or anchor.vertical_relative == "page"
    behind = anchor.behind_doc is True or obj.behind_text is True
    return page_relative and behind


# ---- 水印 ---------------------------------------------------------------------------


def check_no_watermark(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许添加水印：页眉页脚里像水印的形状都算（Word 的文字水印是页眉里的艺术字 / 文本框，图片水印是页眉里
    名称带 Watermark 的图片；由文档模型按名称、形状类型、旋转与页面级定位识别）。

    页眉页脚里贴着页面放、衬在文字下面、但模型没认成水印的图形判不准：没有查出水印而有这种对象时转需人工确认。
    页面背景色 / 背景图不是水印，不在这里判（背景色见页面设置的「不允许页面底色」）。
    """
    unsupported = _switch(expected, "水印")
    if unsupported is not None:
        return unsupported
    part_sections = _part_sections(document)
    violations: list[Violation] = []
    undetermined: list[Any] = []
    kinds: Counter = Counter()
    for obj in document.objects:
        if obj.story not in ("header", "footer"):
            continue
        if obj.watermark_like:
            if obj.kind in ("word_art", "text_box") and obj.textbox_text:
                kind = "文字水印"
                shown = "%s「%s」" % (kind, " ".join(obj.textbox_text.split())[:40])
            else:
                kind = "图片水印" if obj.kind in PICTURE_KINDS else "图形水印"
                shown = "%s%s" % (kind, _object_title(obj))
            kinds[kind] += 1
            violations.append(_object_violation(
                document, part_sections, obj,
                excerpt=clip(obj.textbox_text or obj.descr or "", EXCERPT_MAX_CHARS),
                actual_display=shown,
                detail="要求不允许添加水印；%s里有一个%s（%s）" % (
                    _STORY_NAMES[obj.story], kind, obj.name or obj.descr or OBJECT_LABELS.get(obj.kind, obj.kind)),
            ))
        elif _page_relative_behind(obj):
            undetermined.append(obj)
    notes: list[str] = []
    if undetermined:
        notes.append("页眉页脚里有 %d 个图形贴着页面放、衬在文字下面，判不出是不是水印" % len(undetermined))
    if document.background is not None and document.background.image_part:
        notes.append("文档有页面背景图（%s），不是水印，未计入" % document.background.image_part)
    summary = "没有水印" if not kinds else "%d 个水印（%s）" % (sum(kinds.values()), _listing(kinds))
    return CheckResult(
        violations=tuple(violations), actual_summary=summary, notes=tuple(notes),
        undetermined=len(undetermined), undetermined_what="个页眉页脚里的图形（判不出是不是水印）",
    )


# ---- 图片 ---------------------------------------------------------------------------


def check_no_image(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许插入图片：行内 / 浮动图片、图表、图示、图片占位符，以及没有 ProgID、只有图像预览的 OLE 对象，每个算一处。

    形状 / 文本框 / 艺术字不算图片（它们由「不允许插入形状」那一项管）；带 ProgID 的嵌入对象（如 Excel 工作表）
    按不是图片处理，但写进覆盖说明；页面背景图也不是插入的图片，只提醒。
    """
    unsupported = _switch(expected, "图片")
    if unsupported is not None:
        return unsupported
    part_sections = _part_sections(document)
    violations: list[Violation] = []
    kinds: Counter = Counter()
    embedded: Counter = Counter()
    for obj in document.objects:
        if obj.kind in PICTURE_KINDS:
            label = OBJECT_LABELS[obj.kind]
            kinds[label] += 1
            violations.append(_object_violation(
                document, part_sections, obj,
                actual_display="%s%s" % (label, _object_title(obj)),
                detail="要求不允许插入图片；这里有一个%s%s" % (label, _object_title(obj)),
            ))
        elif obj.kind == "ole_object" and not (obj.prog_id or "").strip():
            kinds[OBJECT_LABELS["ole_object"]] += 1
            violations.append(_object_violation(
                document, part_sections, obj,
                actual_display="OLE 对象（图像预览）%s" % _object_title(obj),
                detail="要求不允许插入图片；这里有一个只有图像预览的 OLE 对象%s（没有 ProgID，按图片计）" % _object_title(obj),
            ))
        elif obj.kind == "ole_object":
            embedded[obj.prog_id] += 1
    notes: list[str] = []
    if embedded:
        notes.append("另有 %d 个嵌入的 OLE 对象（%s），按不是图片处理，未计违规" % (
            sum(embedded.values()), "、".join("%s×%d" % pair for pair in sorted(embedded.items()))))
    if document.background is not None and document.background.image_part:
        notes.append("文档有页面背景图（%s），未计违规" % document.background.image_part)
    summary = "没有图片" if not kinds else "%d 处图片类对象（%s）" % (sum(kinds.values()), _listing(kinds))
    return CheckResult(violations=tuple(violations), actual_summary=summary, notes=tuple(notes))


# ---- 电子签章 -----------------------------------------------------------------------

#: 包级数字签名不在文档模型里：每次都写进覆盖说明
PACKAGE_SIGNATURE_NOTE = "包级数字签名（文件里的 _xmlsignatures）不在文档模型里，这一项看不到；要确认请右键文件 → 属性 → 数字签名"

#: 签名行 / 签章对象的 ProgID（Word 的签名行是 Office.SignatureLine 一类的 OLE 对象）
_SIGNATURE_PROG = re.compile(r"signature|signline", re.IGNORECASE)
#: 名称 / 替代文字里的签章字样
_SIGNATURE_NAME = re.compile(r"signature|签章|签名|印章|盖章|公章|电子章|\bseal\b|\bstamp\b", re.IGNORECASE)
#: 文本框 / 艺术字里的文字像一枚章
_SEAL_TEXT = re.compile(r"公章|专用章|印章|签章|合同章|财务章")


def signature_reason(obj: Any) -> Optional[str]:
    """这个图形对象为什么像电子签章；不像返回 None（返回值是给人看的原因）。"""
    prog_id = (obj.prog_id or "").strip()
    if obj.kind == "ole_object" and prog_id and _SIGNATURE_PROG.search(prog_id):
        return "签名行 / 签章对象（ProgID：%s）" % prog_id
    if _SIGNATURE_NAME.search(" ".join(text for text in (obj.name, obj.descr) if text)):
        return "名称或替代文字带签章字样的%s" % OBJECT_LABELS.get(obj.kind, obj.kind)
    if obj.kind in ("text_box", "word_art") and obj.textbox_text and _SEAL_TEXT.search(obj.textbox_text):
        return "文字像一枚章的%s" % OBJECT_LABELS[obj.kind]
    return None


def check_no_e_signature(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许电子签章：签名行 / 签章类的 OLE 对象、名称带签章字样的图形、文字像一枚章的文本框，每个算一处。

    判不准的（没有查到签章而有这些对象时转需人工确认）：看不出是不是印章 / 签名图形的图片（引擎不看图片内容）、
    没有 ProgID 的 OLE 对象。包级数字签名（``_xmlsignatures``）不在文档模型里，这一项看不到。
    """
    unsupported = _switch(expected, "电子签章")
    if unsupported is not None:
        return unsupported
    part_sections = _part_sections(document)
    violations: list[Violation] = []
    unknown_pictures: list[Any] = []
    unknown_oles: list[Any] = []
    for obj in document.objects:
        reason = signature_reason(obj)
        if reason is not None:
            shown = "疑似电子签章：%s%s" % (reason, _object_title(obj))
            violations.append(_object_violation(
                document, part_sections, obj,
                excerpt=clip(obj.textbox_text or "", EXCERPT_MAX_CHARS),
                actual_display=shown,
                detail="要求不允许电子签章；%s里有一个%s%s" % (
                    _STORY_NAMES.get(obj.story, "正文") if obj.story != MAIN_STORY else "正文", reason, _object_title(obj)),
            ))
        elif obj.kind in ("inline_picture", "anchored_picture"):
            unknown_pictures.append(obj)
        elif obj.kind == "ole_object" and not (obj.prog_id or "").strip():
            unknown_oles.append(obj)
    undetermined = len(unknown_pictures) + len(unknown_oles)
    what = []
    if unknown_pictures:
        what.append("%d 张图片" % len(unknown_pictures))
    if unknown_oles:
        what.append("%d 个 OLE 对象" % len(unknown_oles))
    notes = (PACKAGE_SIGNATURE_NOTE,)
    if not violations:
        summary = "没有发现签名行或签章对象"
        if undetermined:
            summary += "，但有 %s 判不出" % "、".join(what)
    else:
        summary = "%d 处疑似电子签章" % len(violations)
    return CheckResult(
        violations=tuple(violations), actual_summary=summary, notes=notes,
        undetermined=undetermined, undetermined_what="个图形对象（判不出是不是印章 / 签名图形）",
    )


# ---- 文档属性 -----------------------------------------------------------------------

#: 会暴露身份的文档属性：(对象, 属性名, 中文名)。来自 docProps/core.xml 与 docProps/app.xml
IDENTITY_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("core_properties", "creator", "作者"),
    ("core_properties", "last_modified_by", "最后修改者"),
    ("app_properties", "company", "单位"),
    ("app_properties", "manager", "负责人"),
)


def check_metadata(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """检查文档作者 / 单位：作者、最后修改者、单位、负责人这几项属性里有值就算不符合，逐项各记一条文档级记录。

    模板路径、自定义属性不逐个判（看不出是不是身份信息），有值时写进覆盖说明提醒。
    """
    unsupported = _switch(expected, "文档作者 / 单位")
    if unsupported is not None:
        return unsupported
    violations: list[Violation] = []
    filled: list[str] = []
    for owner, name, label in IDENTITY_FIELDS:
        value = getattr(getattr(document, owner), name, None)
        if value is None or not str(value).strip():
            continue
        value = str(value).strip()
        filled.append(label)
        violations.append(document_violation(
            "文档属性 · %s" % label, excerpt=value,
            actual_value={"part": "docProps/core.xml" if owner == "core_properties" else "docProps/app.xml",
                          "property": name, "label": label, "value": value},
            actual_display="%s：%s" % (label, value),
            detail="要求检查文档作者 / 单位；文档属性「%s」是「%s」" % (label, value),
        ))
    notes: list[str] = []
    for label, value in (("模板", document.app_properties.template), ("挂接模板", document.settings.attached_template)):
        if value and ("/" in value or "\\" in value):
            notes.append("文档属性「%s」是「%s」，路径里可能带本机用户名，请人工看一眼" % (label, value))
    if document.custom_properties:
        notes.append("文档有 %d 个自定义属性（%s），未逐个判断是否带身份信息" % (
            len(document.custom_properties), "、".join(prop.name for prop in document.custom_properties[:10])))
    if document.settings.remove_personal_information is True:
        notes.append("文档开着「保存时从文件属性中删除个人信息」")
    if not filled:
        summary = "文档属性里没有作者、最后修改者、单位、负责人"
    else:
        summary = "文档属性里有：%s" % "、".join(filled)
    return CheckResult(violations=tuple(violations), actual_summary=summary, notes=tuple(notes))


# ---- 编制软件 -----------------------------------------------------------------------


def is_word_application(application: str) -> bool:
    """文档属性里的应用程序名是不是 Microsoft Word（「Microsoft Office Word」「Microsoft Word 16.0」都算；
    「WPS Office」「WPS 文字」不算）。"""
    folded = application.casefold()
    return "word" in folded and "wps" not in folded and "kingsoft" not in folded


def check_editor(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """须用 Word 编写：看文档属性的应用程序名（``docProps/app.xml`` 的 Application）。

    是 Word → 通过；是别的软件 → 不通过（一条文档级记录，写明实际的应用程序与版本）；文档属性里没有应用程序名
    → 判不准，转需人工确认。这个属性由编写软件自己写入，只能作参考。
    """
    unsupported = _switch(expected, "编制软件")
    if unsupported is not None:
        return unsupported
    application = document.app_properties.application
    version = document.app_properties.app_version
    note = "应用程序名由编写软件自行写入文档属性，只能作参考"
    if application is None or not application.strip():
        return CheckResult(
            actual_summary="文档属性里没有应用程序名", notes=(note,),
            undetermined=1, undetermined_what="项文档属性（应用程序名）",
        )
    application = application.strip()
    shown = "%s（版本 %s）" % (application, version) if version else application
    if is_word_application(application):
        return CheckResult(actual_summary="编制软件：%s" % shown, notes=(note,))
    return CheckResult(
        violations=(document_violation(
            "文档属性 · 应用程序", excerpt=application,
            actual_value={"part": "docProps/app.xml", "property": "Application", "application": application,
                          "app_version": version},
            actual_display=application,
            detail="要求须用 Word 编写；文档属性记录的编制软件是「%s」" % shown,
        ),),
        actual_summary="编制软件：%s" % shown, notes=(note,),
    )


#: 本模块的 8 个检查函数
ALL_CHECKS: tuple[Any, ...] = (
    check_no_zero_width, check_no_revisions, check_no_watermark, check_no_image, check_no_e_signature,
    check_metadata, check_no_comments, check_editor,
)


__all__ = [
    "ALL_CHECKS",
    "DOCUMENT_STORY",
    "IDENTITY_FIELDS",
    "INVISIBLE_CHARS",
    "OBJECT_LABELS",
    "PACKAGE_SIGNATURE_NOTE",
    "PICTURE_KINDS",
    "REVISION_LABELS",
    "TEXT_STORIES",
    "check_editor",
    "check_metadata",
    "check_no_comments",
    "check_no_e_signature",
    "check_no_image",
    "check_no_revisions",
    "check_no_watermark",
    "check_no_zero_width",
    "document_violation",
    "invisible_name",
    "is_word_application",
    "signature_reason",
]
