"""文字类检查（纯函数）：正文字体 / 正文字号 / 正文颜色、标题通用字体 / 标题通用字号、行距。

每个检查函数的签名都是 ``(document, results, expected) -> CheckResult``：输入文档模型、归类结果和要求的
机器值（``CheckItem.value``），输出全部违规 + 实际值概况；不碰数据库、不看等级。落库由 runner 做。

实际值口径：

- **字体**：按文字片段（有效格式一致的 run）的**东亚字体**（``RunProps.fonts.eastAsia``）计，权重是片段里
  用东亚槽位显示的字符数（中日韩文字、全角符号）。西文与数字走西文字体，不参与。字体名比较见
  ``measure.font_key``。一个段落里只要有一个东亚字符不在要求的字体里，这个段落就是一处违规。
- **字号**：按片段的有效字号（半磅值）计，权重是片段里全部可见字符数。
- **颜色**：看片段的有效文字颜色是否纯黑（RGB 000000）；没设颜色与「自动色」都按黑；算不出 RGB 的主题色判不准。
- **行距**：按段落的有效行距（``ParaProps``，文档默认值 → 样式链 → 编号级别 → 直接格式合并后）。没写行距按
  Word 的缺省——单倍。单倍 = 倍数 1；倍数与磅值各留半个最小单位的容差（Word 只能存 1/240 行与 1 缇）。

一段一条违规记录，但**每处都报**：记录的字符偏移取覆盖全部违规文字的范围，``actual_value`` 按不合规的取值分列，
每个取值带字数和它的每一处区间（``spans``）——同一段里混排两种字号 / 两种颜色，两种都列出来、位置也留着；
``detail`` 写明一共几处。没有违规但有判不准的文字（字体 / 字号 / 颜色解析不出来）时 ``undetermined > 0``，
由 ``finalize`` 转需人工确认。
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Callable, Iterable, Optional

from backend.services.blind_check_docx.classify import ClassificationResults
from backend.services.blind_check_docx.model import MARKER_CHARS, DocxDocument, Paragraph, RunProps
from backend.services.blind_check_docx.segments import build_segments

from backend.services.blind_check_engine.measure import (
    _uses_east_asia,
    color_facts,
    color_label,
    fmt_number,
    font_key,
    has_cjk_font,
    line_spacing_actual,
    share_summary,
    size_label,
)
from backend.services.blind_check_engine.scope import body_classes, excerpt_of, heading_classes, location_of, pick
from backend.services.blind_check_engine.types import (
    DETAIL_MAX_CHARS,
    DISPLAY_MAX_CHARS,
    MAIN_STORY,
    CheckResult,
    Violation,
    clip,
)

#: 取值函数：有效字符格式 → (比较键, 展示名)；None 表示判不准
Attr = Callable[[RunProps], Optional[tuple[Any, str]]]
#: 权重函数：片段文字 → (字数, 首字偏移, 末字偏移 + 1)
Weight = Callable[[str, RunProps], tuple[int, int, int]]


# ---------------------------------------------------------------------------
# 机器值形态的校验与展示
# ---------------------------------------------------------------------------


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


def fonts_display(names: list[str]) -> str:
    """字体要求的规范写法（与取值规范化的展示串一致）。"""
    return "、".join(names)


def spacing_display(expected: dict) -> str:
    """行距机器值的规范写法（与取值规范化的展示串一致）。"""
    rule = expected.get("rule")
    if rule == "single":
        return "单倍行距"
    if rule == "multiple":
        return "%s倍行距" % fmt_number(float(expected["multiple"]))
    if rule == "exact":
        return "固定值%s磅" % fmt_number(float(expected["pt"]))
    return ""


def _expected_spacing(expected: Any) -> Optional[dict]:
    """行距要求的机器值：{rule: single | multiple | exact, …}；不是就返回 None。"""
    if not isinstance(expected, dict):
        return None
    rule = expected.get("rule")
    if rule == "single":
        return {"rule": "single"}
    if rule == "multiple" and _is_number(expected.get("multiple")) and expected["multiple"] > 0:
        return {"rule": "multiple", "multiple": float(expected["multiple"])}
    if rule == "exact" and _is_number(expected.get("pt")) and expected["pt"] > 0:
        return {"rule": "exact", "pt": float(expected["pt"])}
    return None


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


# ---------------------------------------------------------------------------
# 通用扫描：按片段统计某个字符属性的取值
# ---------------------------------------------------------------------------


def _weight_all(text: str, _props: RunProps) -> tuple[int, int, int]:
    """全部可见字符（去掉记号字符）。"""
    first = last = -1
    count = 0
    for offset, ch in enumerate(text):
        if ch in MARKER_CHARS:
            continue
        if first < 0:
            first = offset
        last = offset
        count += 1
    return count, first, last + 1


def _weight_east_asia(text: str, props: RunProps) -> tuple[int, int, int]:
    """用东亚字体槽位显示的字符。"""
    hint = props.fonts.hint
    first = last = -1
    count = 0
    for offset, ch in enumerate(text):
        if ch in MARKER_CHARS or not _uses_east_asia(ch, hint):
            continue
        if first < 0:
            first = offset
        last = offset
        count += 1
    return count, first, last + 1


def _merge_spans(spans: Iterable[tuple[int, int]]) -> list[list[int]]:
    """把同一取值的违规区间按起点排好，相邻 / 重叠的并成一处：[(0, 2), (5, 7), (2, 3)] → [[0, 3], [5, 7]]。"""
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _scan(
    picked: list[tuple[Any, Paragraph]],
    *,
    attr: Attr,
    weight: Weight,
    accept: Callable[[Any], bool],
    expected_display: str,
    unit: str,
    value_of: Callable[[Any, Any, int], dict],
    unknown_what: str,
    empty_note: str,
) -> CheckResult:
    """对 ``picked`` 里的段落逐段扫描：``attr`` 给出 (比较键, 展示名)，``accept`` 判合规。

    返回全部违规与按字数的占比概况；判不准的字数记进 ``undetermined``；一个字符都没量到时落「不适用」
    （``empty_note``）。

    **违规记录一段一条，但每处都报**：记录的 ``char_start`` / ``char_end`` 是覆盖本段全部违规文字的范围，
    ``actual_value`` 按不合规的取值分列，每个取值带字数和它的每一处区间（``spans``，段落文本里的半开区间，
    相邻的同取值区间已并成一处）——同一段里混排两种字号 / 两种颜色，两种都列出来、各自的位置也留着。
    ``detail`` 里写明一共几处。

    **占比概况**按文档里实际写的值分列（显式黑色与自动色各一栏，判定时都按黑），数量降序、并列按文档先后。
    """
    totals: Counter = Counter()  # 键是展示名；Counter 保留首次出现的次序
    violations: list[Violation] = []
    undetermined = 0
    for _item, paragraph in picked:
        bad: Counter = Counter()
        bad_values: dict[Any, str] = {}  # 比较键 → 展示名；插入顺序 = 本段里首次出现的次序
        bad_spans: dict[Any, list[tuple[int, int]]] = {}
        start = end = None
        for segment in build_segments(paragraph):
            value = attr(segment.run_props)
            count, first, last = weight(segment.text, segment.run_props)
            if not count:
                continue
            if value is None:
                undetermined += count
                totals[None] += count
                continue
            key, display = value
            totals[display] += count
            if accept(key):
                continue
            bad[key] += count
            bad_values.setdefault(key, display)
            span_start, span_end = segment.char_start + first, segment.char_start + last
            bad_spans.setdefault(key, []).append((span_start, span_end))
            start = span_start if start is None else min(start, span_start)
            end = span_end if end is None else max(end, span_end)
        if not bad:
            continue
        order = sorted(bad_values, key=lambda key: -bad[key])  # 字数降序；并列按首次出现
        places: dict[Any, list[list[int]]] = {key: _merge_spans(bad_spans[key]) for key in order}
        names = "、".join("%s %d 字" % (bad_values[key], bad[key]) for key in order)
        total_bad = sum(bad.values())
        place_count = sum(len(spans) for spans in places.values())
        how_many = "本段有 %d 处、共 %d 个字" % (place_count, total_bad) if place_count > 1 else "本段有 %d 个字" % total_bad
        violations.append(
            Violation(
                paragraph_index=paragraph.index,
                char_start=start,
                char_end=end,
                story=MAIN_STORY,
                section_index=paragraph.section_index,
                location_label=location_of(paragraph),
                excerpt=excerpt_of(paragraph),
                actual_value=[{**value_of(key, bad_values[key], bad[key]), "spans": places[key]} for key in order],
                actual_display=clip(names, DISPLAY_MAX_CHARS),
                detail=clip("要求%s；%s不是：%s" % (expected_display, how_many, names), DETAIL_MAX_CHARS),
            )
        )
    summary = share_summary(totals, label_of=lambda key: "未识别" if key is None else str(key), unit=unit)
    return CheckResult(
        violations=tuple(violations),
        actual_summary=summary,
        undetermined=undetermined,
        undetermined_what=unknown_what,
        not_applicable_note=None if totals else empty_note,
    )


# ---------------------------------------------------------------------------
# 字体 / 字号（正文与标题共用，范围不同）
# ---------------------------------------------------------------------------


def _east_asia_font(props: RunProps) -> Optional[tuple[Any, str]]:
    """片段的东亚字体 → (比较键, 文档里写的字体名)；主题字体解析不出来时为 None。"""
    name = props.fonts.eastAsia
    if not name:
        return None
    return font_key(name), name


def _size(props: RunProps) -> Optional[tuple[Any, str]]:
    """片段的有效字号 → (半磅值, 展示)；哪一层都没写时为 None。"""
    if props.size is None:
        return None
    return props.size, size_label(props.size)


def _font_check(
    document: DocxDocument, results: ClassificationResults, expected: Any, *, classes, scope_name: str
) -> CheckResult:
    names = _expected_fonts(expected)
    if names is None:
        return CheckResult(unsupported="字体要求的机器值不是字体名列表，暂不支持这种要求写法")
    if not has_cjk_font(names):
        return CheckResult(
            unsupported="要求里只有西文字体名（%s）：首批只按东亚字体判，请补写中文字体后重新发起" % fonts_display(names)
        )
    allowed = {font_key(name) for name in names}
    return _scan(
        pick(document, classes(results)),
        attr=_east_asia_font,
        weight=_weight_east_asia,
        accept=lambda key: key in allowed,
        expected_display=fonts_display(names),
        unit="字",
        value_of=lambda _key, display, count: {"font": display, "chars": count},
        unknown_what="个字的字体解析不出来",
        empty_note="%s里没有用东亚字体显示的字符（中日韩文字、全角符号），没有可检查的对象" % scope_name,
    )


def _size_check(document: DocxDocument, results: ClassificationResults, expected: Any, *, classes, scope_name) -> CheckResult:
    size = _expected_size(expected)
    if size is None:
        return CheckResult(unsupported="字号要求的机器值不是半磅值，暂不支持这种要求写法")
    return _scan(
        pick(document, classes(results)),
        attr=_size,
        weight=_weight_all,
        accept=lambda key: key == size,
        expected_display=size_label(size),
        unit="字",
        value_of=lambda key, _display, count: {"half_points": key, "chars": count},
        unknown_what="个字的字号解析不出来",
        empty_note="%s里没有文字，没有可检查的对象" % scope_name,
    )


def check_body_font(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """正文字体：正文段落的东亚字体都应在要求的字体里。"""
    return _font_check(document, results, expected, classes=body_classes, scope_name="正文")


def check_body_size(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """正文字号：正文段落的每个可见字符都应是要求的字号。"""
    return _size_check(document, results, expected, classes=body_classes, scope_name="正文")


def check_heading_font(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """标题通用字体：各级标题（高 / 中置信）的东亚字体都应在要求的字体里。"""
    return _font_check(document, results, expected, classes=heading_classes, scope_name="标题")


def check_heading_size(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """标题通用字号：各级标题（高 / 中置信）的每个可见字符都应是要求的字号（分级覆盖项不在首批）。"""
    return _size_check(document, results, expected, classes=heading_classes, scope_name="标题")


# ---------------------------------------------------------------------------
# 正文颜色（纯黑）/ 行距
# ---------------------------------------------------------------------------


def _text_color(props: RunProps) -> Optional[tuple[Any, str]]:
    """片段的有效文字颜色 → (比较键, 展示)。黑与自动色归到同一个比较键 "black"（判定时自动色按黑）；
    展示仍分开写「黑色（000000）」与「自动色（按黑）」，概况里看得出文档实际写的是哪种；算不出 RGB 的主题色为 None。"""
    kind, rgb = color_facts(props.color)
    if kind in ("auto", "black"):
        return "black", color_label(kind, rgb)
    if kind == "rgb":
        return rgb, color_label(kind, rgb)
    return None


def check_body_color(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """正文颜色（纯黑）：正文文字的有效颜色都应是 RGB 000000；没设颜色与自动色按黑。

    目录里「不允许正文彩色」（``no_color``）与「正文须为纯黑」（``standard_black``）共用这一条：显式的非黑色
    即违规。按 09-12 的暗标修复口径，自动色按黑、不判违规。
    """
    if expected is not True:
        return CheckResult(unsupported="颜色要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    return _scan(
        pick(document, body_classes(results)),
        attr=_text_color,
        weight=_weight_all,
        accept=lambda key: key == "black",
        expected_display="纯黑（RGB 0,0,0）",
        unit="字",
        value_of=lambda key, _display, count: {"rgb": key, "chars": count},
        unknown_what="个字的颜色解析不出来",
        empty_note="正文里没有文字，没有可检查的对象",
    )


def _spacing_matches(want: dict, value: dict, kind: str) -> bool:
    """段落行距是否符合要求（各留半个最小单位的容差）。"""
    rule = want["rule"]
    if rule == "single":
        return kind == "single"
    if rule == "multiple":
        if kind == "single":
            actual = 1.0
        elif kind == "multiple":
            actual = float(value["multiple"])
        else:
            return False
        return abs(actual - want["multiple"]) <= 1 / 480 + 1e-9
    return kind == "exact" and abs(float(value["pt"]) - want["pt"]) <= 0.025 + 1e-9


def check_line_spacing(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """行距：正文段落的有效行距都应是要求的单倍 / 倍数 / 固定值（一段一处，按段数出概况）。"""
    want = _expected_spacing(expected)
    if want is None:
        return CheckResult(unsupported="行距要求的机器值不是「单倍 / 倍数 / 固定值」三种之一，暂不支持这种要求写法")
    expected_display = spacing_display(want)
    totals: Counter = Counter()
    violations: list[Violation] = []
    for _item, paragraph in pick(document, body_classes(results)):
        value, display, kind = line_spacing_actual(paragraph.props)
        totals[display] += 1
        if _spacing_matches(want, value, kind):
            continue
        violations.append(
            Violation(
                paragraph_index=paragraph.index,
                story=MAIN_STORY,
                section_index=paragraph.section_index,
                location_label=location_of(paragraph),
                excerpt=excerpt_of(paragraph),
                actual_value=value,
                actual_display=display,
                detail=clip("要求%s；本段实际是%s" % (expected_display, display), DETAIL_MAX_CHARS),
            )
        )
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=lambda key: str(key), unit="段"),
    )


__all__ = [
    "check_body_color",
    "check_body_font",
    "check_body_size",
    "check_heading_font",
    "check_heading_size",
    "check_line_spacing",
]
