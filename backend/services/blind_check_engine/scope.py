"""检查范围与定位（纯函数）：检查项取哪些段落、位置怎么写给人看。

范围取自段落归类（``blind_check_docx.classify``）：

- **正文** = 正文故事里归 ``body`` 且高 / 中置信的段落（非空——空段落、只有图形的段落归类时就分出去了）。
  表格内文字、文本框、页眉页脚、脚注、封面、目录、题注都**不在正文里**；低置信（``unknown``、手工编号的
  标题候选）也不在——它们由调用方按 ``checks_available`` 决定要不要转需人工确认。
- **标题** = 归 ``heading`` 且高 / 中置信的段落，级别取归类的有效大纲级别。
- **封面区**（``in_cover`` 为真，或类别是 ``cover``）的段落既不进正文也不进标题：封面上的标题字号大、字体也常与
  正文不同，算进去就是假的违规。封面类检查项另有范围，不走这里。
"""

from __future__ import annotations

from typing import Iterable

from backend.services.blind_check_docx.classify import (
    BODY,
    CAPTION,
    COVER,
    HEADING,
    HIGH,
    LOW,
    MEDIUM,
    TOC,
    ClassificationResults,
    ParagraphClass,
)
from backend.services.blind_check_docx.model import MAIN, Paragraph

from backend.services.blind_check_engine.types import EXCERPT_MAX_CHARS, clip

#: 检查范围用到的置信下限（高 / 中）
RELIABLE = (HIGH, MEDIUM)


def in_scope(item: ParagraphClass) -> bool:
    """一段能不能进正文 / 标题的检查范围：高 / 中置信，并且不在封面区（``in_cover`` 为真或类别是「封面」的都不算）。"""
    return item.confidence in RELIABLE and not item.in_cover and item.category != COVER


def body_classes(results: ClassificationResults) -> tuple[ParagraphClass, ...]:
    """正文段落（高 / 中置信、不在封面区，正文故事，按段序号升序）。"""
    return tuple(c for c in results.main if c.category == BODY and in_scope(c))


def heading_classes(results: ClassificationResults) -> tuple[ParagraphClass, ...]:
    """标题段落（高 / 中置信、不在封面区，正文故事，按段序号升序）。"""
    return tuple(c for c in results.main if c.category == HEADING and in_scope(c))


def heading_classes_of_level(results: ClassificationResults, level: int) -> tuple[ParagraphClass, ...]:
    """某一级的标题段落（任务 15：分级覆盖项的范围）。同 :func:`heading_classes`，只取归类级别等于 ``level`` 的。"""
    return tuple(c for c in results.main if c.category == HEADING and c.level == level and in_scope(c))


def caption_classes(results: ClassificationResults) -> tuple[ParagraphClass, ...]:
    """题注段落（高 / 中置信、不在封面区，正文故事，按段序号升序）。"""
    return tuple(c for c in results.main if c.category == CAPTION and in_scope(c))


def toc_classes(results: ClassificationResults) -> tuple[ParagraphClass, ...]:
    """目录段落（高 / 中置信、不在封面区，正文故事，按段序号升序）。"""
    return tuple(c for c in results.main if c.category == TOC and in_scope(c))


def pick(document, classes: Iterable[ParagraphClass]) -> list[tuple[ParagraphClass, Paragraph]]:
    """归类结果 → [(归类, 段落对象)]，跳过越界的段序号。"""
    picked: list[tuple[ParagraphClass, Paragraph]] = []
    for item in classes:
        if item.index is not None and 1 <= item.index <= len(document.paragraphs):
            picked.append((item, document.paragraphs[item.index - 1]))
    return picked


def figure_classes(results: ClassificationResults) -> tuple[ParagraphClass, ...]:
    """图表范围内的段落归类（任务 12：表格内文字与文本框）：正文故事里归「表格内文字」「文本框」（文本框架段落）的段落，
    加上文本框故事里的段落；都要高 / 中置信、不在封面区。先是正文故事的（按段序号），再是各文本框的（按装载顺序）。"""
    main = (c for c in results.main if c.category in ("table_text", "textbox") and in_scope(c))
    boxes = (c for c in results.others if c.category == "textbox" and c.confidence in RELIABLE and not c.in_cover)
    return tuple(main) + tuple(boxes)


def suspect_heading_classes(results: ClassificationResults) -> tuple[ParagraphClass, ...]:
    """疑似标题（任务 39）：正文故事里低置信的标题——带手工编号的，和没套标题样式、只凭「居中短行 + 后面紧跟正文 / 分页」认出的。
    它们既不进正文范围（:func:`body_classes`）也不进可靠标题范围（:func:`heading_classes`），检查项要提示用户人工核对时从这里取。
    不在封面区的那部分用 ``[c for c in suspect_heading_classes(results) if not c.in_cover]``。"""
    return tuple(c for c in results.main if c.category == HEADING and c.confidence == LOW)


def pick_scope(
    document, results: ClassificationResults, classes: Iterable[ParagraphClass]
) -> list[tuple[ParagraphClass, Paragraph]]:
    """同 :func:`pick`，另外能把文本框里的段落对上：文本框故事的归类结果与 ``document.textboxes`` 里的段落
    按装载顺序一一对应（数量对不上时一个也不取，宁可不判）。"""
    box_paragraphs = [p for box in document.textboxes for p in box.paragraphs]
    box_items = [c for c in results.others if c.story == "textbox"]
    by_item = dict(zip(box_items, box_paragraphs)) if len(box_items) == len(box_paragraphs) else {}
    picked: list[tuple[ParagraphClass, Paragraph]] = []
    for item in classes:
        if item.index is not None:
            if 1 <= item.index <= len(document.paragraphs):
                picked.append((item, document.paragraphs[item.index - 1]))
        elif item in by_item:
            picked.append((item, by_item[item]))
    return picked


def location_of(paragraph: Paragraph) -> str:
    """正文段落的位置：「第 123 段」。"""
    return "第 %d 段" % paragraph.index if paragraph.index is not None else "第 %d 段" % paragraph.index_in_story


def excerpt_of(paragraph: Paragraph) -> str:
    """原文摘录：去掉记号字符，压掉换行，截到上限。"""
    return clip(" ".join(paragraph.visible_text.split()), EXCERPT_MAX_CHARS)


def section_label(indexes: Iterable[int]) -> str:
    """一组节序号（0 起）的展示：单个「第 2 节」，连续「第 1–3 节」，不连续「第 1、3、5 节」。"""
    values = sorted(set(indexes))
    if not values:
        return ""
    if len(values) == 1:
        return "第 %d 节" % (values[0] + 1)
    if values == list(range(values[0], values[-1] + 1)):
        return "第 %d–%d 节" % (values[0] + 1, values[-1] + 1)
    return "第 %s 节" % "、".join(str(value + 1) for value in values)


def story_name(kind: str, part: str, ordinal: int) -> str:
    """来源故事的名字：``header-1`` / ``footer-2`` / ``textbox-3``；正文是 ``main``。

    部件名（如 ``word/header1.xml``）里带序号就用它，否则按同类部件的次序编号。
    """
    if kind == MAIN:
        return MAIN
    stem = part.rsplit("/", 1)[-1]
    digits = ""
    for ch in reversed(stem):
        if ch.isdigit():
            digits = ch + digits
        elif digits:
            break
    return "%s-%s" % (kind, digits or ordinal)


__all__ = [
    "RELIABLE", "body_classes", "caption_classes", "excerpt_of", "figure_classes", "heading_classes", "in_scope",
    "heading_classes_of_level",
    "location_of", "pick", "pick_scope",
    "section_label", "story_name", "toc_classes",
    "suspect_heading_classes",
]
