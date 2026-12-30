"""字形与颜色类检查（纯函数，任务 12）：加粗 / 倾斜 / 下划线 / 删除线 / 着重号 / 底纹 / 边框 / 彩色 / 纯黑 /
字符间距与缩放 / 西文字体 / 严格区分仿宋，范围覆盖标题、正文、图表内文字（表格内文字与文本框）、题注、目录。

每个检查函数的签名都是 ``(document, results, expected) -> CheckResult``（同 checks_text）：输入文档模型、归类结果和
要求的机器值，输出全部违规 + 实际值概况；不碰数据库、不看等级。落库由 runner 做。

口径：

- **字**：只数看得见的字——去掉记号字符（制表符、换行、行内对象……）和空白。空白显示不出加粗 / 颜色，不参与。
- **按有效格式判**：样式带来的字形（标题样式自带加粗、表格样式带的底纹……）已由文档模型合并进片段的 ``RunProps``，
  这里只看片段（有效格式一致的文字）的最终显示效果。段落底纹 / 段落边框 / 单元格底纹是段落级的，算到该段全部文字上。
- **开关类「不得有 X」**（机器值 True）：范围内有文字带着 X 即违规；False 由 runner 记「未设置」，不会调到这里。
- **彩色**：显式的非黑文字色，或彩色的突出显示（荧光笔）；没设颜色与自动色按黑（同任务 07 的正文颜色口径），白色突出显示
  白底上看不见、不算。算不出 RGB 的主题色 / 文字填充判不准，转需人工确认。
- **一条违规记录 = 一个检测项在一个段落上的一处不符合**：记录的字符偏移覆盖本段全部违规文字，``actual_value`` 按违规的
  字形分列，每个带字数和每一处的区间（``spans``）；同一段里加粗与倾斜并列的算一条、在记录里分别列明。
"""

from __future__ import annotations

import functools
import unicodedata
from collections import Counter
from typing import Any, Callable, Iterable, Optional

from backend.services.blind_check_docx.classify import ClassificationResults
from backend.services.blind_check_docx.model import (
    MARKER_CHARS,
    DocxDocument,
    Fonts,
    Paragraph,
    RunProps,
    Shading,
)
from backend.services.blind_check_docx.segments import build_segments

from backend.services.blind_check_engine.measure import (
    color_facts,
    color_label,
    fmt_number,
    font_key,
    share_summary,
    size_label,
)
from backend.services.blind_check_engine.scope import (
    body_classes,
    caption_classes,
    excerpt_of,
    figure_classes,
    heading_classes,
    location_of,
    pick,
    pick_scope,
    toc_classes,
)
from backend.services.blind_check_engine.types import (
    DETAIL_MAX_CHARS,
    DISPLAY_MAX_CHARS,
    MAIN_STORY,
    CheckResult,
    Violation,
    clip,
)

#: 一个违规的字形：``key`` 是归并同一种字形的比较键，``label`` 给人看，第三个是写进 actual_value 的键值
Aspect = tuple[str, str, dict]
#: 一段文字（片段）上的违规字形；返回 None 表示这一段的这个属性判不准
Facts = Callable[[Paragraph, RunProps], Optional[tuple[Aspect, ...]]]


# ---------------------------------------------------------------------------
# 机器值形态的校验与展示
# ---------------------------------------------------------------------------


def _expected_switch(expected: Any, what: str = "开关") -> Optional[bool]:
    """开关要求的机器值：True / False；其它形态返回 None（暂不支持）。"""
    if isinstance(expected, bool):
        return expected
    return None


def _expected_number(expected: Any) -> Optional[dict]:
    """数值要求：单值 → {"min": v, "max": v}；区间 {"min", "max"} 原样；其它形态返回 None。"""
    def number(value: Any) -> bool:
        return not isinstance(value, bool) and isinstance(value, (int, float))

    if number(expected):
        return {"min": float(expected), "max": float(expected)}
    if isinstance(expected, dict) and number(expected.get("min")) and number(expected.get("max")):
        low, high = float(expected["min"]), float(expected["max"])
        return {"min": low, "max": high} if low <= high else None
    return None


def _number_display(want: dict, unit: str) -> str:
    """数值要求的规范写法：单值「0.5磅」，区间「0.3-0.6磅」。"""
    low, high = fmt_number(want["min"]), fmt_number(want["max"])
    return "%s%s" % (low, unit) if low == high else "%s-%s%s" % (low, high, unit)


def _in_range(value: float, want: dict, tolerance: float) -> bool:
    return want["min"] - tolerance <= value <= want["max"] + tolerance


def _expected_fonts(expected: Any) -> Optional[list[str]]:
    """字体要求的机器值：非空的字体名列表；不是就返回 None（暂不支持）。"""
    if isinstance(expected, list) and expected and all(isinstance(name, str) and name.strip() for name in expected):
        return expected
    return None


def _expected_size(expected: Any) -> Optional[int]:
    """字号要求的机器值：正整数的半磅值；不是就返回 None。"""
    if isinstance(expected, bool) or not isinstance(expected, int) or expected <= 0:
        return None
    return expected


def _unsupported(note: str) -> CheckResult:
    return CheckResult(unsupported=note)


# ---------------------------------------------------------------------------
# 共用：字数权重、违规记录、按字形扫描
# ---------------------------------------------------------------------------


#: 取段落：归类结果 → [(归类, 段落对象)]
Picker = Callable[[DocxDocument, ClassificationResults, Any], list[tuple[Any, Paragraph]]]


def _glyph_offsets(text: str) -> tuple[int, int, int]:
    """片段里看得见的字：去掉记号字符与空白 → (字数, 首字偏移, 末字偏移 + 1)；一个字都没有时首末为 -1 / 0。"""
    first = last = -1
    count = 0
    for offset, ch in enumerate(text):
        if ch in MARKER_CHARS or ch.isspace():
            continue
        if first < 0:
            first = offset
        last = offset
        count += 1
    return count, first, last + 1


def _merge_spans(spans: Iterable[tuple[int, int]]) -> list[list[int]]:
    """同一取值的违规区间按起点排好，相邻 / 重叠的并成一处：[(0, 2), (5, 7), (2, 3)] → [[0, 3], [5, 7]]。"""
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


#: 一条违规的实际值：(展示名, 写进 actual_value 的键值, 字数, 合并后的区间)
Entry = tuple[str, dict, int, list[list[int]]]


def _record(
    item: Any, paragraph: Paragraph, entries: list[Entry], places: list[list[int]], total_bad: int, *, expected_display: str
) -> Violation:
    """一段的违规记录。``entries`` 是按字形分列的实际值（已按字数降序），``places`` 是本段全部违规文字合并后的区间
    （同一个字既加粗又倾斜只算一处），``total_bad`` 是违规的字数。每个实际值补上字数与区间写进 ``actual_value``，
    记录的字符偏移取覆盖全部违规文字的范围。非正文故事的段落（文本框）没有正文段序号，位置用归类给出的
    「文本框 N 第 M 段」。"""
    names = "、".join("%s %d 字" % (label, count) for label, _value, count, _spans in entries)
    how_many = "本段有 %d 处、共 %d 个字" % (len(places), total_bad) if len(places) > 1 else "本段有 %d 个字" % total_bad
    return Violation(
        paragraph_index=paragraph.index,
        char_start=places[0][0],
        char_end=places[-1][1],
        story=paragraph.story or MAIN_STORY,
        section_index=paragraph.section_index,
        location_label=item.location or location_of(paragraph),
        excerpt=excerpt_of(paragraph),
        actual_value=[{**value, "chars": count, "spans": spans} for _label, value, count, spans in entries],
        actual_display=clip(names, DISPLAY_MAX_CHARS),
        detail=clip("要求%s；%s不符合：%s" % (expected_display, how_many, names), DETAIL_MAX_CHARS),
    )


def _entries(bad: dict[Any, tuple[str, dict, int, list[tuple[int, int]]]]) -> list[Entry]:
    """{(比较键): (展示名, 实际值, 字数, 区间)} → 按字数降序、并列按首次出现的 Entry 列表（区间已合并）。"""
    ranked = sorted(bad.values(), key=lambda entry: -entry[2])
    return [(label, value, count, _merge_spans(spans)) for label, value, count, spans in ranked]


def _summary(totals: Counter) -> str:
    return share_summary(totals, label_of=lambda key: "未识别" if key is None else str(key), unit="字")


def _undetermined(chars: int, objects: int, what: str) -> tuple[int, str]:
    """判不准的数量与量词短语：文字属性解析不出来的按「个字」计，图表 / 图示 / 嵌入对象按「个对象」计，两者都有时合并成「处」。"""
    if objects and not chars:
        return objects, "个对象里的文字没法检查"
    if objects:
        return chars + objects, "处没法判（文字属性解析不出来，或对象里的文字读不到）"
    return chars, what


def _scan_aspects(
    picked: list[tuple[Any, Paragraph]],
    facts: Facts,
    *,
    ok_label: str,
    expected_display: str,
    scope_name: str,
    unknown_what: str = "个字的字形判不出来",
    extra_undetermined: int = 0,
    notes: tuple[str, ...] = (),
) -> CheckResult:
    """逐段扫描：``facts`` 给出片段上的违规字形（None = 判不准）。没有违规字形的意思记 ``ok_label``；
    有几种字形并列时按「加粗、倾斜」这样的组合记。一个字都没量到时落「不适用」。"""
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for item, paragraph in picked:
        bad: dict[str, tuple[str, dict, int, list[tuple[int, int]]]] = {}
        hit_spans: list[tuple[int, int]] = []
        hit_total = 0
        for segment in build_segments(paragraph):
            count, first, last = _glyph_offsets(segment.text)
            if not count:
                continue
            found = facts(paragraph, segment.run_props)
            if found is None:
                undetermined += count
                totals[None] += count
                continue
            if not found:
                totals[ok_label] += count
                continue
            totals["、".join(aspect[1] for aspect in found)] += count
            span = (segment.char_start + first, segment.char_start + last)
            hit_spans.append(span)
            hit_total += count
            for key, label, data in found:
                _label, _data, old_count, spans = bad.get(key, (label, data, 0, []))
                bad[key] = (label, data, old_count + count, spans + [span])
        if bad:
            violations.append(_record(
                item, paragraph, _entries(bad), _merge_spans(hit_spans), hit_total, expected_display=expected_display))
    undetermined, what = _undetermined(undetermined, extra_undetermined, unknown_what)
    return CheckResult(
        violations=tuple(violations),
        actual_summary=_summary(totals),
        notes=notes,
        undetermined=undetermined,
        undetermined_what=what,
        not_applicable_note=None if totals else "%s里没有文字，没有可检查的对象" % scope_name,
    )


#: 检查函数：纯函数，输入文档模型 + 归类结果 + 要求的机器值
CheckFunc = Callable[[DocxDocument, ClassificationResults, Any], CheckResult]


# ---------------------------------------------------------------------------
# 字形事实：一个片段上有哪些违规字形
# ---------------------------------------------------------------------------


def _on(key: str, label: str, value: dict, present: bool) -> tuple[Aspect, ...]:
    return ((key, label, value),) if present else ()


def _bold(_paragraph: Paragraph, props: RunProps) -> Optional[tuple[Aspect, ...]]:
    return _on("bold", "加粗", {"bold": True}, props.bold is True)


def _italic(_paragraph: Paragraph, props: RunProps) -> Optional[tuple[Aspect, ...]]:
    return _on("italic", "倾斜", {"italic": True}, props.italic is True)


def _underline(_paragraph: Paragraph, props: RunProps) -> Optional[tuple[Aspect, ...]]:
    return _on("underline", "下划线", {"underline": props.underline}, props.underline not in (None, "none"))


def _strike(_paragraph: Paragraph, props: RunProps) -> Optional[tuple[Aspect, ...]]:
    if props.double_strike is True:
        return (("double_strike", "双删除线", {"double_strike": True}),)
    return _on("strike", "删除线", {"strike": True}, props.strike is True)


def _emphasis(_paragraph: Paragraph, props: RunProps) -> Optional[tuple[Aspect, ...]]:
    return _on("emphasis", "着重号", {"emphasis": props.emphasis}, props.emphasis not in (None, "none"))


def _run_border(_paragraph: Paragraph, props: RunProps) -> Optional[tuple[Aspect, ...]]:
    return _on("border", "字符边框", {"border": "字符边框"}, props.borders is not None and props.borders.has_visible)


def _para_border(paragraph: Paragraph, _props: RunProps) -> Optional[tuple[Aspect, ...]]:
    borders = paragraph.props.borders
    return _on("border", "段落边框", {"border": "段落边框"}, borders is not None and borders.has_visible)


def _shading_aspects(shading: Optional[Shading], kind: str) -> Optional[tuple[Aspect, ...]]:
    """底纹：看得见 → 违规；没设或看不见（nil、自动填充）→ 没有；填充是算不出来的主题色 → None（判不准）。"""
    if shading is None:
        return ()
    if shading.is_visible:
        pattern = shading.val != "clear" and shading.val or ""
        detail = "、".join(part for part in ("图案 %s" % pattern if pattern else "", "填充 %s" % shading.fill) if part)
        return (("shading", "%s底纹" % kind, {"shading": "%s底纹（%s）" % (kind, detail)}),)
    if shading.val not in (None, "nil") and shading.fill is None and shading.theme_fill is not None:
        return None
    return ()


def _char_shading(_paragraph: Paragraph, props: RunProps) -> Optional[tuple[Aspect, ...]]:
    return _shading_aspects(props.shading, "字符")


def _para_shading(paragraph: Paragraph, _props: RunProps) -> Optional[tuple[Aspect, ...]]:
    return _shading_aspects(paragraph.props.shading, "段落")


def _cell_shading(paragraph: Paragraph, _props: RunProps) -> Optional[tuple[Aspect, ...]]:
    return _shading_aspects(paragraph.cell.shading, "单元格") if paragraph.cell is not None else ()


def _any(*facts: Facts) -> Facts:
    """几种字形合在一起判：任一种判不准，这一段就是判不准。"""

    def combined(paragraph: Paragraph, props: RunProps) -> Optional[tuple[Aspect, ...]]:
        found: list[Aspect] = []
        for one in facts:
            part = one(paragraph, props)
            if part is None:
                return None
            found.extend(part)
        return tuple(found)

    return combined


# ---------------------------------------------------------------------------
# 开关类「不得有 X」：范围内有文字带着 X 即违规
# ---------------------------------------------------------------------------


def _pick_main(document: DocxDocument, _results: ClassificationResults, classes) -> list[tuple[Any, Paragraph]]:
    return pick(document, classes)


def _forbid(
    classes, facts: Facts, *, expected_display: str, ok_label: str, scope_name: str, picker: Picker = _pick_main,
    unknown_what: str = "个字的字形判不出来", unchecked: Optional[Callable] = None,
) -> CheckFunc:
    def check(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
        if expected is not True:
            return _unsupported("要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
        extra, note = unchecked(document, results) if unchecked else (0, "")
        return _scan_aspects(
            picker(document, results, classes(results)), facts,
            ok_label=ok_label, expected_display=expected_display, scope_name=scope_name, unknown_what=unknown_what,
            extra_undetermined=extra, notes=(note,) if note else (),
        )

    check.__doc__ = expected_display
    return check


_HEADING = dict(scope_name="标题")
_BODY = dict(scope_name="正文")

#: 标题：不得加粗 / 倾斜 / 加下划线 / 着重号 / 删除线 / 边框 / 底纹；「标题不得倾斜 / 下划线」
check_heading_no_bold = _forbid(heading_classes, _bold, expected_display="标题不加粗", ok_label="不加粗", **_HEADING)
check_heading_no_italic = _forbid(heading_classes, _italic, expected_display="标题不倾斜", ok_label="不倾斜", **_HEADING)
check_heading_no_underline = _forbid(
    heading_classes, _underline, expected_display="标题不加下划线", ok_label="不加下划线", **_HEADING)
check_heading_font_extra = _forbid(
    heading_classes, _any(_italic, _underline),
    expected_display="标题不倾斜、不加下划线", ok_label="不倾斜、不加下划线", **_HEADING)
check_heading_no_emphasis = _forbid(
    heading_classes, _emphasis, expected_display="标题无着重号", ok_label="无着重号", **_HEADING)
check_heading_no_strike = _forbid(heading_classes, _strike, expected_display="标题无删除线", ok_label="无删除线", **_HEADING)
check_heading_no_border = _forbid(
    heading_classes, _any(_run_border, _para_border), expected_display="标题不设边框", ok_label="无边框", **_HEADING)
check_heading_no_shading = _forbid(
    heading_classes, _any(_char_shading, _para_shading), expected_display="标题无底纹", ok_label="无底纹", **_HEADING)

#: 正文：底纹 / 边框 / 着重号 / 删除线 / 「正文禁止加粗、倾斜、下划线」
check_body_font_extra = _forbid(
    body_classes, _any(_bold, _italic, _underline),
    expected_display="正文不加粗、不倾斜、不加下划线", ok_label="不加粗、不倾斜、不加下划线", **_BODY)
check_body_no_shading = _forbid(
    body_classes, _any(_char_shading, _para_shading), expected_display="正文无底纹", ok_label="无底纹", **_BODY)
check_body_no_border = _forbid(
    body_classes, _any(_run_border, _para_border), expected_display="正文不设边框", ok_label="无边框", **_BODY)
check_body_no_emphasis = _forbid(
    body_classes, _emphasis, expected_display="正文无着重号", ok_label="无着重号", **_BODY)
check_body_no_strike = _forbid(
    body_classes, _strike, expected_display="正文无删除线", ok_label="无删除线", **_BODY)


# ---------------------------------------------------------------------------
# 加粗的正向要求：标题必须加粗、某一级标题加粗 / 不加粗
# ---------------------------------------------------------------------------


#: 取值函数：有效字符格式 → (比较键, 展示名, 写进 actual_value 的键值)；None 表示判不准
Attr = Callable[[RunProps], Optional[tuple[Any, str, dict]]]
#: 权重函数：片段文字 → (字数, 首字偏移, 末字偏移 + 1)
Weight = Callable[[str, RunProps], tuple[int, int, int]]


def _weight_all(text: str, _props: RunProps) -> tuple[int, int, int]:
    return _glyph_offsets(text)


def _scan_values(
    picked: list[tuple[Any, Paragraph]],
    *,
    attr: Attr,
    weight: Weight,
    accept: Callable[[Any], bool],
    expected_display: str,
    empty_note: str,
    unknown_what: str,
    notes: tuple[str, ...] = (),
    extra_undetermined: int = 0,
) -> CheckResult:
    """逐段扫描一个单值属性：``attr`` 给出片段的取值，``accept`` 判合规，``weight`` 给出算数的字。
    违规记录按不合规的取值分列；一个字都没量到时落「不适用」（``empty_note``）。"""
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = extra_undetermined
    for item, paragraph in picked:
        bad: dict[Any, tuple[str, dict, int, list[tuple[int, int]]]] = {}
        hit_spans: list[tuple[int, int]] = []
        hit_total = 0
        for segment in build_segments(paragraph):
            count, first, last = weight(segment.text, segment.run_props)
            if not count:
                continue
            value = attr(segment.run_props)
            if value is None:
                undetermined += count
                totals[None] += count
                continue
            key, display, data = value
            totals[display] += count
            if accept(key):
                continue
            span = (segment.char_start + first, segment.char_start + last)
            hit_spans.append(span)
            hit_total += count
            _d, _v, old_count, spans = bad.get(key, (display, data, 0, []))
            bad[key] = (display, data, old_count + count, spans + [span])
        if bad:
            violations.append(_record(
                item, paragraph, _entries(bad), _merge_spans(hit_spans), hit_total, expected_display=expected_display))
    return CheckResult(
        violations=tuple(violations),
        actual_summary=_summary(totals),
        notes=notes,
        undetermined=undetermined,
        undetermined_what=unknown_what,
        not_applicable_note=None if totals else empty_note,
    )


def is_bold(props: RunProps) -> bool:
    """一段文字最终显示是不是加粗（有效格式：哪一层都没写即不加粗）。"""
    return props.bold is True


def bold_ranges(paragraph: Paragraph) -> tuple[list[list[int]], list[list[int]]]:
    """段落里加粗的字的区间与不加粗的字的区间（段落文本里的半开区间，已合并相邻段；不含记号字符与空白）。
    给标题分级格式这类检查复用。"""
    bold: list[tuple[int, int]] = []
    plain: list[tuple[int, int]] = []
    for segment in build_segments(paragraph):
        first = last = -1
        for offset, ch in enumerate(segment.text):
            if ch in MARKER_CHARS or ch.isspace():
                continue
            if first < 0:
                first = offset
            last = offset
        if first < 0:
            continue
        (bold if is_bold(segment.run_props) else plain).append((segment.char_start + first, segment.char_start + last + 1))
    return _merge_spans(bold), _merge_spans(plain)


def _bold_state(props: RunProps) -> Optional[tuple[Any, str, dict]]:
    bold = is_bold(props)
    return bold, "加粗" if bold else "未加粗", {"bold": bold}


def _bold_scan(picked, *, want: bool, expected_display: str, empty_note: str) -> CheckResult:
    return _scan_values(
        picked, attr=_bold_state, weight=_weight_all, accept=lambda key: key is want,
        expected_display=expected_display, empty_note=empty_note, unknown_what="个字的加粗判不出来",
    )


_NOT_A_SWITCH = "加粗要求的机器值应为开关（是 / 否），暂不支持这种要求写法"


def check_heading_must_bold(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """标题必须加粗：各级标题（高 / 中置信）的每个字都应是加粗的。"""
    if expected is not True:
        return _unsupported(_NOT_A_SWITCH)
    return _bold_scan(
        pick(document, heading_classes(results)), want=True, expected_display="标题加粗",
        empty_note="标题里没有文字，没有可检查的对象")


def _level_bold_check(level: int) -> CheckFunc:
    def check(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
        if not isinstance(expected, bool):
            return _unsupported(_NOT_A_SWITCH)
        name = "%d 级标题" % level
        picked = pick(document, [c for c in heading_classes(results) if c.level == level])
        if not picked:
            return CheckResult(not_applicable_note="文档里没有可判定的%s段落，本项没有可检查的对象" % name)
        return _bold_scan(
            picked, want=expected, expected_display="%s%s" % (name, "加粗" if expected else "不加粗"),
            empty_note="%s里没有文字，没有可检查的对象" % name)

    check.__doc__ = "%d 级标题加粗" % level
    return check


check_heading_lv1_must_bold = _level_bold_check(1)
check_heading_lv2_must_bold = _level_bold_check(2)
check_heading_lv3_must_bold = _level_bold_check(3)
check_heading_lv4_must_bold = _level_bold_check(4)
check_heading_lv5_must_bold = _level_bold_check(5)
check_heading_lv6_must_bold = _level_bold_check(6)
check_heading_lv7_must_bold = _level_bold_check(7)


# ---------------------------------------------------------------------------
# 图表内文字（表格内文字与文本框）：不得加粗 / 倾斜、下划线 / 着重号 / 删除线 / 底纹；彩色 / 纯黑
# ---------------------------------------------------------------------------


_UNCHECKED_KINDS = {"chart": "图表", "diagram": "图示", "ole_object": "嵌入对象"}


def unchecked_figure_text(document: DocxDocument, results: ClassificationResults) -> tuple[int, str]:
    """图表 / 图示 / 嵌入对象里的文字不在 docx 正文里，图表范围的字形检查看不到。返回 (没检查的对象数, 说明)；
    封面区里的不算。没检查的对象记成「判不准」，没有查出违规时这一项转需人工确认。"""
    counts: Counter = Counter()
    for obj in document.objects:
        if obj.kind not in _UNCHECKED_KINDS or obj.story != MAIN_STORY:
            continue
        anchor = results.main[obj.paragraph_index - 1] if obj.paragraph_index and 1 <= obj.paragraph_index <= len(results.main) else None
        if anchor is not None and anchor.in_cover:
            continue
        counts[_UNCHECKED_KINDS[obj.kind]] += 1
    total = sum(counts.values())
    if not total:
        return 0, ""
    return total, "文档里有%s，其中的文字不在 docx 正文里，本项没有检查，需人工确认" % "、".join(
        "%s %d 个" % (kind, count) for kind, count in counts.items())


def _pick_figure(document: DocxDocument, results: ClassificationResults, _classes) -> list[tuple[Any, Paragraph]]:
    return pick_scope(document, results, figure_classes(results))


_FIGURE = dict(scope_name="图表范围内（表格内文字与文本框）", picker=_pick_figure, unchecked=unchecked_figure_text)

#: 图表：「图表内字体额外设置」按倾斜 + 下划线判（加粗另有「不允许图表加粗」一项）
check_figure_font_extra = _forbid(
    figure_classes, _any(_italic, _underline),
    expected_display="图表内文字不倾斜、不加下划线", ok_label="不倾斜、不加下划线", **_FIGURE)
check_figure_no_bold = _forbid(figure_classes, _bold, expected_display="图表内文字不加粗", ok_label="不加粗", **_FIGURE)
check_figure_no_emphasis = _forbid(
    figure_classes, _emphasis, expected_display="图表内文字无着重号", ok_label="无着重号", **_FIGURE)
check_figure_no_strike = _forbid(
    figure_classes, _strike, expected_display="图表内文字无删除线", ok_label="无删除线", **_FIGURE)
#: 图表底纹：字符底纹、段落底纹，另有单元格底纹（目录别名「不允许表格单元格底纹」）
check_figure_no_shading = _forbid(
    figure_classes, _any(_char_shading, _para_shading, _cell_shading),
    expected_display="图表内文字与单元格无底纹", ok_label="无底纹", **_FIGURE)


# ---------------------------------------------------------------------------
# 彩色 / 纯黑：标题、图表内文字、目录（正文两项在 checks_text）
# ---------------------------------------------------------------------------

_HIGHLIGHT_NAMES = {
    "yellow": "黄色", "green": "绿色", "cyan": "青色", "magenta": "洋红", "blue": "蓝色", "red": "红色",
    "darkBlue": "深蓝", "darkCyan": "深青", "darkGreen": "深绿", "darkMagenta": "深洋红", "darkRed": "深红",
    "darkYellow": "深黄", "darkGray": "深灰", "lightGray": "浅灰", "black": "黑色",
}


def _color_facts(with_highlight: bool) -> Facts:
    """显式的非黑文字色即违规；``with_highlight`` 时彩色的突出显示（荧光笔）也算（白色突出显示白底上看不见，不算）。
    没设颜色与自动色按黑；算不出 RGB 的主题色 / 文字填充判不准。"""

    def facts(_paragraph: Paragraph, props: RunProps) -> Optional[tuple[Aspect, ...]]:
        kind, rgb = color_facts(props.color)
        if kind == "unknown":
            return None
        found: list[Aspect] = []
        if kind == "rgb":
            found.append(("color", color_label(kind, rgb), {"rgb": rgb}))
        if with_highlight and props.highlight not in (None, "none", "white"):
            found.append(("highlight", "突出显示（%s）" % _HIGHLIGHT_NAMES.get(props.highlight, props.highlight),
                          {"highlight": props.highlight}))
        return tuple(found)

    return facts


_COLOR = dict(ok_label="黑色", unknown_what="个字的颜色解析不出来")

#: 「不允许加色 / 彩色」：非黑文字色，或彩色的突出显示
check_heading_no_color = _forbid(
    heading_classes, _color_facts(True), expected_display="标题文字为黑色、无彩色突出显示", **_HEADING, **_COLOR)
check_figure_no_color = _forbid(
    figure_classes, _color_facts(True), expected_display="图表内文字为黑色、无彩色突出显示", **_FIGURE, **_COLOR)
check_toc_no_color = _forbid(
    toc_classes, _color_facts(True), expected_display="目录文字为黑色、无彩色突出显示", scope_name="目录", **_COLOR)
#: 「须为纯黑」：只看文字颜色（同任务 07 的正文纯黑口径：自动色按黑）
check_heading_standard_black = _forbid(
    heading_classes, _color_facts(False), expected_display="标题文字为纯黑（RGB 0,0,0）", **_HEADING, **_COLOR)
check_figure_standard_black = _forbid(
    figure_classes, _color_facts(False), expected_display="图表内文字为纯黑（RGB 0,0,0）", **_FIGURE, **_COLOR)


# ---------------------------------------------------------------------------
# 字符间距 / 字符缩放：要求数值（单值或区间），或要求保持标准
# ---------------------------------------------------------------------------


def _spacing_aspects(_paragraph: Paragraph, props: RunProps) -> Optional[tuple[Aspect, ...]]:
    """字符间距（w:spacing，缇）不为 0，或字符缩放（w:w，%）不为 100%。"""
    found: list[Aspect] = []
    if props.char_spacing:
        found.append(("spacing", "字符间距%s磅" % fmt_number(props.char_spacing / 20), {"spacing_pt": props.char_spacing / 20}))
    if props.char_scale is not None and props.char_scale != 100:
        found.append(("scale", "字符缩放%d%%" % props.char_scale, {"scale_percent": props.char_scale}))
    return tuple(found)


_STANDARD = "字符间距与缩放均为标准"
_STANDARD_KW = dict(facts=_spacing_aspects, ok_label=_STANDARD)

check_heading_no_custom_char_spacing = _forbid(
    heading_classes, expected_display="标题字符间距与缩放为标准", **_STANDARD_KW, **_HEADING)
check_body_no_custom_char_spacing = _forbid(
    body_classes, expected_display="正文字符间距与缩放为标准", **_STANDARD_KW, **_BODY)
check_figure_no_custom_char_spacing = _forbid(
    figure_classes, expected_display="图表内文字字符间距与缩放为标准", **_STANDARD_KW, **_FIGURE)
check_toc_no_custom_char_spacing = _forbid(
    toc_classes, expected_display="目录字符间距与缩放为标准", **_STANDARD_KW,
    scope_name="目录", unknown_what="个字的字符间距判不出来")


def _spacing_attr(props: RunProps) -> Optional[tuple[Any, str, dict]]:
    points = (props.char_spacing or 0) / 20
    return points, "标准" if not points else "%s磅" % fmt_number(points), {"spacing_pt": points}


def _scale_attr(props: RunProps) -> Optional[tuple[Any, str, dict]]:
    percent = props.char_scale if props.char_scale is not None else 100
    return percent, "标准（100%）" if percent == 100 else "%d%%" % percent, {"scale_percent": percent}


def _number_check(
    classes, *, attr: Attr, unit: str, tolerance: float, what: str, scope_name: str, picker: Picker = _pick_main
) -> CheckFunc:
    """数值要求的检查：机器值是数值或区间；0 表示「不限」（目录口径），落不适用。比较留 ``tolerance`` 的容差。"""

    def check(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
        want = _expected_number(expected)
        if want is None:
            return _unsupported("%s要求的机器值不是数值或区间，暂不支持这种要求写法" % what)
        if want == {"min": 0.0, "max": 0.0}:
            return CheckResult(not_applicable_note="%s要求为 0（不限），本项没有要检查的内容" % what)
        return _scan_values(
            picker(document, results, classes(results)), attr=attr, weight=_weight_all,
            accept=lambda key: _in_range(key, want, tolerance),
            expected_display="%s%s" % (what, _number_display(want, unit)),
            empty_note="%s里没有文字，没有可检查的对象" % scope_name, unknown_what="个字的%s判不出来" % what,
        )

    check.__doc__ = what
    return check


#: 字符间距以磅计（Word 存缇，1 磅 = 20 缇），留半个缇的容差
_SPACING_KW = dict(attr=_spacing_attr, unit="磅", tolerance=0.025, what="字符间距")
_SCALE_KW = dict(attr=_scale_attr, unit="%", tolerance=0, what="字符缩放")

check_heading_char_spacing = _number_check(heading_classes, **_SPACING_KW, scope_name="标题")
check_body_char_spacing = _number_check(body_classes, **_SPACING_KW, scope_name="正文")
check_heading_char_scale = _number_check(heading_classes, **_SCALE_KW, scope_name="标题")
check_body_char_scale = _number_check(body_classes, **_SCALE_KW, scope_name="正文")


# ---------------------------------------------------------------------------
# 字体按字符的槽位判：西文字体（ascii / hAnsi 槽位）、目录与题注的东亚字体
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=16)
def _probe(hint: Optional[str]) -> Fonts:
    return Fonts(ascii="a", hAnsi="h", eastAsia="e", cs="c", hint=hint)


def _slot(ch: str, hint: Optional[str]) -> Optional[str]:
    """这个字符用哪个字体槽位显示：a / h = 西文（ascii / hAnsi），e = 东亚，c = 复杂文字。"""
    return _probe(hint).for_char(ch)


def _western_indices(text: str, props: RunProps) -> list[int]:
    """用西文字体显示的字符（英文、数字、半角标点……）在片段里的下标。"""
    hint = props.fonts.hint
    return [offset for offset, ch in enumerate(text)
            if ch not in MARKER_CHARS and not ch.isspace() and _slot(ch, hint) in ("a", "h")]


def _east_asia_indices(text: str, props: RunProps) -> list[int]:
    """用东亚字体显示的字符（中日韩文字、全角符号）在片段里的下标。"""
    hint = props.fonts.hint
    return [offset for offset, ch in enumerate(text)
            if ch not in MARKER_CHARS and not ch.isspace() and _slot(ch, hint) == "e"]


def _scan_chars(
    picked: list[tuple[Any, Paragraph]],
    *,
    indices: Callable[[str, RunProps], list[int]],
    value_of: Callable[[RunProps, str], Optional[tuple[Any, str, dict]]],
    accept: Callable[[Any], bool],
    expected_display: str,
    empty_note: str,
    unknown_what: str,
    extra_undetermined: int = 0,
    notes: tuple[str, ...] = (),
) -> CheckResult:
    """逐字扫描：``indices`` 挑出算数的字，``value_of`` 给出每个字的取值（None = 判不准），``accept`` 判合规。
    同一段里同一种取值的字并成一项。"""
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for item, paragraph in picked:
        bad: dict[Any, tuple[str, dict, int, list[tuple[int, int]]]] = {}
        hit_spans: list[tuple[int, int]] = []
        hit_total = 0
        for segment in build_segments(paragraph):
            if not _glyph_offsets(segment.text)[0]:
                continue
            for offset in indices(segment.text, segment.run_props):
                value = value_of(segment.run_props, segment.text[offset])
                if value is None:
                    undetermined += 1
                    totals[None] += 1
                    continue
                key, display, data = value
                totals[display] += 1
                if accept(key):
                    continue
                span = (segment.char_start + offset, segment.char_start + offset + 1)
                hit_spans.append(span)
                hit_total += 1
                _d, _data, old_count, spans = bad.get(key, (display, data, 0, []))
                bad[key] = (display, data, old_count + 1, spans + [span])
        if bad:
            violations.append(_record(
                item, paragraph, _entries(bad), _merge_spans(hit_spans), hit_total, expected_display=expected_display))
    undetermined, what = _undetermined(undetermined, extra_undetermined, unknown_what)
    return CheckResult(
        violations=tuple(violations),
        actual_summary=_summary(totals),
        notes=notes,
        undetermined=undetermined,
        undetermined_what=what,
        not_applicable_note=None if totals else empty_note,
    )


def _western_font_value(props: RunProps, ch: str) -> Optional[tuple[Any, str, dict]]:
    name = props.fonts.for_char(ch)
    if not name:
        return None
    return font_key(name), name, {"font": name}


def _east_asia_font_value(props: RunProps, _ch: str) -> Optional[tuple[Any, str, dict]]:
    name = props.fonts.eastAsia
    if not name:
        return None
    return font_key(name), name, {"font": name}


def _font_names_check(
    classes, *, indices, value_of, scope_name: str, empty_note: str, unknown_what: str, picker: Picker = _pick_main,
    unchecked: Optional[Callable] = None,
) -> CheckFunc:
    """字体名要求的检查：算数的字的字体都应在要求的字体里。"""
    empty_note = empty_note % scope_name if "%s" in empty_note else empty_note

    def check(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
        names = _expected_fonts(expected)
        if names is None:
            return _unsupported("字体要求的机器值不是字体名列表，暂不支持这种要求写法")
        allowed = {font_key(name) for name in names}
        extra, note = unchecked(document, results) if unchecked else (0, "")
        return _scan_chars(
            picker(document, results, classes(results)), indices=indices, value_of=value_of,
            accept=lambda key: key in allowed, expected_display="、".join(names), empty_note=empty_note, unknown_what=unknown_what,
            extra_undetermined=extra, notes=(note,) if note else (),
        )

    check.__doc__ = scope_name
    return check


_WESTERN_KW = dict(
    indices=_western_indices, value_of=_western_font_value, unknown_what="个西文字符的字体解析不出来",
    empty_note="%s里没有英文、数字等西文字符，没有可检查的对象",
)

#: 西文字体：英文与数字用西文槽位（ascii / hAnsi）显示，按西文槽位的字体名判
check_heading_west_font_names = _font_names_check(heading_classes, **_WESTERN_KW, scope_name="标题")
check_body_west_font_names = _font_names_check(body_classes, **_WESTERN_KW, scope_name="正文")
check_figure_west_font_names = _font_names_check(
    figure_classes, **_WESTERN_KW, scope_name="图表内文字", picker=_pick_figure, unchecked=unchecked_figure_text)


def _follows_chinese_value(props: RunProps, ch: str) -> Optional[tuple[Any, str, dict]]:
    """旧口径「西文跟随中文字体」：同一个片段里西文槽位的字体与东亚槽位的字体是不是同一种。"""
    western, chinese = props.fonts.for_char(ch), props.fonts.eastAsia
    if not western or not chinese:
        return None
    same = font_key(western) == font_key(chinese)
    display = "西文跟随中文字体" if same else "西文用%s、中文用%s" % (western, chinese)
    return same, display, {"western_font": western, "east_asia_font": chinese}


def _follows_chinese(classes, scope_name: str, picker: Picker = _pick_main, unchecked: Optional[Callable] = None) -> CheckFunc:
    def check(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
        if expected is not True:
            return _unsupported("要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
        extra, note = unchecked(document, results) if unchecked else (0, "")
        return _scan_chars(
            picker(document, results, classes(results)), indices=_western_indices, value_of=_follows_chinese_value,
            accept=lambda key: key is True, expected_display="西文字体与中文字体一致（旧口径）",
            empty_note="%s里没有英文、数字等西文字符，没有可检查的对象" % scope_name,
            unknown_what="个西文字符的字体解析不出来", extra_undetermined=extra, notes=(note,) if note else (),
        )

    check.__doc__ = "%s：西文跟随中文字体" % scope_name
    return check


check_heading_check_west_font = _follows_chinese(heading_classes, "标题")
check_body_check_west_font = _follows_chinese(body_classes, "正文")
check_figure_check_west_font = _follows_chinese(figure_classes, "图表内文字", _pick_figure, unchecked_figure_text)


# ---------------------------------------------------------------------------
# 目录：字体 / 字号 / 不得加粗、倾斜、下划线、删除线、着重号、底纹；题注：字体 / 字号
# ---------------------------------------------------------------------------

_TOC = dict(scope_name="目录")
check_toc_no_underline = _forbid(toc_classes, _underline, expected_display="目录文字不加下划线", ok_label="不加下划线", **_TOC)
check_toc_no_bold = _forbid(toc_classes, _bold, expected_display="目录文字不加粗", ok_label="不加粗", **_TOC)
check_toc_no_italic = _forbid(toc_classes, _italic, expected_display="目录文字不倾斜", ok_label="不倾斜", **_TOC)
check_toc_no_strike = _forbid(toc_classes, _strike, expected_display="目录文字无删除线", ok_label="无删除线", **_TOC)
check_toc_no_emphasis = _forbid(toc_classes, _emphasis, expected_display="目录文字无着重号", ok_label="无着重号", **_TOC)
check_toc_no_shading = _forbid(
    toc_classes, _any(_char_shading, _para_shading), expected_display="目录文字无底纹", ok_label="无底纹", **_TOC)

_EAST_ASIA_KW = dict(indices=_east_asia_indices, value_of=_east_asia_font_value)
_NO_CJK = "里没有用东亚字体显示的字符（中日韩文字、全角符号），没有可检查的对象"

#: 目录字体 / 题注字体：按东亚槽位显示的字符（中日韩文字、全角符号）判，西文与页码走西文字体、不参与
check_toc_font = _font_names_check(
    toc_classes, **_EAST_ASIA_KW, scope_name="目录", unknown_what="个字的目录字体解析不出来", empty_note="目录" + _NO_CJK)
check_figure_caption_font_names = _font_names_check(
    caption_classes, **_EAST_ASIA_KW, scope_name="题注", unknown_what="个字的题注字体解析不出来", empty_note="题注" + _NO_CJK)


def _size_attr(props: RunProps) -> Optional[tuple[Any, str, dict]]:
    if props.size is None:
        return None
    return props.size, size_label(props.size), {"half_points": props.size}


def _size_check(classes, scope_name: str) -> CheckFunc:
    def check(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
        size = _expected_size(expected)
        if size is None:
            return _unsupported("字号要求的机器值不是半磅值，暂不支持这种要求写法")
        return _scan_values(
            pick(document, classes(results)), attr=_size_attr, weight=_weight_all, accept=lambda key: key == size,
            expected_display=size_label(size), empty_note="%s里没有文字，没有可检查的对象" % scope_name,
            unknown_what="个字的字号解析不出来",
        )

    check.__doc__ = "%s字号" % scope_name
    return check


check_toc_size = _size_check(toc_classes, "目录")
check_figure_caption_size_half_points = _size_check(caption_classes, "题注")


# ---------------------------------------------------------------------------
# 严格区分仿宋 / 仿宋GB2312：字体比较方式的开关，本项单独判不出
# ---------------------------------------------------------------------------


def _strict_key(name: str) -> str:
    return "".join(unicodedata.normalize("NFKC", name).split()).casefold()


def check_strict_gb2312(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """「严格区分仿宋 / 仿宋GB2312」是字体比较方式的开关（开启后两种字体名不再算同一种），要连同同组的字体要求
    才判得出「要求 GB2312、文档用了普通仿宋」。检查引擎逐项判定，这里拿不到字体要求的取值——**不猜**：
    给出全文仿宋 / 仿宋_GB2312 的用量，落需人工确认；文档里没有仿宋族文字时没有要区分的对象，落不适用。"""
    if expected is not True:
        return _unsupported("要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    plain = gb2312 = 0
    for paragraph in document.iter_paragraphs((MAIN_STORY, "textbox")):
        for segment in build_segments(paragraph):
            name = segment.run_props.fonts.eastAsia
            if not name or font_key(name) != "仿宋":
                continue
            if "gb2312" in _strict_key(name):
                gb2312 += len(_east_asia_indices(segment.text, segment.run_props))
            else:
                plain += len(_east_asia_indices(segment.text, segment.run_props))
    if not plain + gb2312:
        return CheckResult(not_applicable_note="文档里没有用仿宋 / 仿宋_GB2312 显示的文字，本项没有要区分的对象")
    parts = [label for label in (("仿宋 %d 字" % plain) if plain else "", ("仿宋_GB2312 %d 字" % gb2312) if gb2312 else "") if label]
    return CheckResult(
        actual_summary=" / ".join(parts),
        notes=("本项是字体比较方式的开关，要连同同组的字体要求（正文字体、标题字体……）一起才判得出；检查引擎逐项判定，"
               "拿不到那些项的取值，请对照实际用量人工核对，或在字体要求里直接写全名（仿宋_GB2312 或仿宋）",),
        undetermined=plain + gb2312,
        undetermined_what="个仿宋族文字的取舍",
    )


__all__ = [
    "bold_ranges", "check_body_char_scale", "check_body_char_spacing", "check_body_check_west_font",
    "check_body_font_extra", "check_body_no_border", "check_body_no_custom_char_spacing", "check_body_no_emphasis",
    "check_body_no_shading", "check_body_no_strike", "check_body_west_font_names", "check_figure_caption_font_names",
    "check_figure_caption_size_half_points", "check_figure_check_west_font", "check_figure_font_extra",
    "check_figure_no_bold", "check_figure_no_color", "check_figure_no_custom_char_spacing", "check_figure_no_emphasis",
    "check_figure_no_shading", "check_figure_standard_black", "check_figure_west_font_names",
    "check_heading_char_scale", "check_heading_char_spacing", "check_heading_check_west_font", "check_heading_font_extra",
    "check_heading_lv1_must_bold", "check_heading_lv2_must_bold", "check_heading_lv3_must_bold",
    "check_heading_lv4_must_bold", "check_heading_lv5_must_bold", "check_heading_lv6_must_bold",
    "check_heading_lv7_must_bold", "check_heading_must_bold", "check_heading_no_border", "check_heading_no_bold",
    "check_heading_no_color", "check_heading_no_custom_char_spacing", "check_heading_no_emphasis", "check_heading_no_italic",
    "check_heading_no_shading", "check_heading_no_strike", "check_heading_no_underline", "check_heading_standard_black",
    "check_heading_west_font_names", "check_strict_gb2312", "check_toc_font", "check_toc_no_bold", "check_toc_no_color",
    "check_toc_no_custom_char_spacing", "check_toc_no_emphasis", "check_toc_no_italic", "check_toc_no_shading",
    "check_toc_no_strike", "check_toc_no_underline", "check_toc_size", "is_bold", "unchecked_figure_text",
]
