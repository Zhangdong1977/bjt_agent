"""段落与排版类检查（纯函数，任务 13）：对齐、缩进、段前段后、空行、空格、文字方向、网格、大纲级别、分页符、目录。

每个检查函数的签名都是 ``(document, results, expected) -> CheckResult``（与 ``checks_text`` 相同）：输入文档模型、
归类结果和要求的机器值，输出全部违规 + 实际值概况；不碰数据库、不看等级。

实际值口径：

- **一律按有效格式判定**（``Paragraph.props``：文档默认值 → 表格样式 → 段落样式链 → 编号级别 → 直接格式）。
- **对齐**：``w:jc``；哪一层都没写按 Word 的缺省——左对齐（``start`` / ``end`` 按从左到右的段落折成左 / 右）。
- **段前段后**：``beforeLines`` / ``afterLines`` 有值时以它为准（与 Word 一致），否则看 ``before`` / ``after``；
  自动间距（``beforeAutospacing``）算有间距。
- **「字符」缩进的换算依据**：Word 写入时同时写「字符」值（``w:firstLineChars`` 等，百分之一字符）和折算好的缇值，
  显示按字符值——所以有效格式里**有字符值时直接用字符值**（与 Word 显示一致）。**字符值为 0 不算有值**：那是这一层
  关闭字符单位、按缇值算（Word 的行为；WPS 按厘米设置缩进时写的正是 ``firstLineChars="0"`` 配缇值，2026-12-28 用户反馈的
  217 段「首行缩进 0 字符」误报即此），解析时就记成没有（``styles._parse_ind``）。只有缇值时（别的软件生成、或用户
  按厘米 / 磅设置）按**段落自己的字号**折算：1 字符 = 段落标记的有效字号（``w:sz`` 的半磅值 × 10 缇；小四 12 磅 → 240 缇，
  四号 14 磅 → 280 缇；MS Word / WPS 实测与文档默认字号无关），段落没写字号才是文档默认字号（``docDefaults`` 的 ``w:sz``）；
  所在节定义了字符网格（``w:docGrid`` 的 ``linesAndChars`` / ``snapToChars``）且带 ``charSpace`` 时，字宽再乘
  ``1 + charSpace / 4096``（``charSpace`` 的单位是 1/4096 字符）。字号拿不到、折算不了时记「判不准」（转需人工确认），不猜。
  容差：字符值 0.005 字符；缇值折算 0.1 字符（缇是整数、字号又有半磅档，Word 界面按厘米两位小数显示，用标尺拖出来的
  缩进常比整字符多出几个百分点——真实样本里有 2.08 字符的「2 字符」）；「不得缩进」按 0.05 字符以内算 0（WPS 会写出
  -0.01 字符这样的噪声值）。
- **空行**：段落没有看得见的文字、也没有图形对象即空行；带分节符的段落不算（它承载分节符），但**文档最后一段**
  带分节符的空段算（WPS 常这样收尾，目录说明里点名计入）；只带分页符的空段交给「不允许插入分页符」去报，这里不重复。
  封面区、表格单元格里、文本框里的空段不算。
- **空格**：只看可见字符里的空格——半角空格（U+0020）、不换行空格（U+00A0）与全角空格（U+3000）各算一种，
  按码点计；制表符、换行、分页符这些记号字符不算空格。全角空格**计入违规**并单独列出来（它是可见的空白字符，
  用两个全角空格冒充首行缩进正是这一项要查的）。
- **文字方向**：段落自己的 ``w:textDirection``，没写沿用所在节的，都没写按横排从左到右。
- **分页符**：段内的手动分页符（``w:br w:type="page"``）；「段前分页」是段落属性、分节符是另一类符号，都不计入。
- **目录**：以段落归类为准——归为「目录」且高 / 中置信的段落（TOC 域、目录样式、目录标题之后的带页码条目）。
  只有低置信的零散条目时判不准。
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Callable, Optional

from backend.services.blind_check_docx.classify import (
    BODY,
    COVER,
    LOW,
    TOC,
    ClassificationResults,
    ParagraphClass,
)
from backend.services.blind_check_docx.model import COLUMN_BREAK_CHAR, PAGE_BREAK_CHAR, DocxDocument, Paragraph, ParaProps
from backend.services.blind_check_docx.units import twips_to_cm, twips_to_pt
from backend.services.blind_check_engine.checks_text import _expected_spacing, _spacing_matches, spacing_display
from backend.services.blind_check_engine.measure import fmt_number, line_spacing_actual, share_summary
from backend.services.blind_check_engine.scope import body_classes, caption_classes, excerpt_of, location_of, pick, toc_classes
from backend.services.blind_check_engine.types import (
    DETAIL_MAX_CHARS,
    DISPLAY_MAX_CHARS,
    MAIN_STORY,
    CheckResult,
    Violation,
    clip,
)

#: 一段的实际值：(是否合规 None = 判不准, 机器值, 展示串)
Actual = tuple[Optional[bool], Any, str]

#: 对齐方式的比较键 → 展示
ALIGN_LABELS: dict[str, str] = {
    "left": "左对齐", "center": "居中", "right": "右对齐", "both": "两端对齐", "distribute": "分散对齐",
    "thaidistribute": "泰语分散对齐", "mediumkashida": "中等喀什达对齐", "numtab": "数字对齐",
}
_TEXT_DIRECTIONS: dict[str, str] = {"lrtb": "横排从左到右", "tbrl": "竖排从右到左", "tblr": "竖排从左到右"}

TOLERANCE_CHARS = 0.005  # 字符值的比较容差
TOLERANCE_FROM_TWIPS = 0.1  # 缇值折算成字符后的比较容差
TOLERANCE_NO_INDENT = 0.05  # 「不得缩进」：字符值在这个范围内算 0


# ---------------------------------------------------------------------------
# 机器值形态的校验与展示
# ---------------------------------------------------------------------------


def align_key(value: Optional[str]) -> str:
    """``w:jc`` 的值 → 比较键（不分大小写；start / end 按从左到右的段落折成 left / right）；没写按左对齐。"""
    key = (value or "left").casefold()
    return {"start": "left", "end": "right"}.get(key, key)


def align_display(key: str) -> str:
    return ALIGN_LABELS.get(key, "其它对齐方式（%s）" % key)


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def expected_chars(expected: Any) -> Optional[tuple[float, float]]:
    """缩进要求的机器值 → (下限, 上限)，单位字符。数值或 {min, max} 区间按本项口径（字符）计；
    {value, unit} 形态按单位换算成缇后留给调用方折算（这里只认字符）。不是这些形态返回 None。"""
    if isinstance(expected, dict):
        if "value" in expected:
            unit = str(expected.get("unit") or "字符")
            if unit == "字符" and _is_number(expected["value"]):
                return float(expected["value"]), float(expected["value"])
            return None
        low, high = expected.get("min"), expected.get("max")
        if _is_number(low) and _is_number(high) and low <= high:
            return float(low), float(high)
        return None
    if _is_number(expected):
        return float(expected), float(expected)
    return None


def _within(value: float, low: float, high: float, tolerance: float) -> bool:
    return low - tolerance <= value <= high + tolerance


def chars_display(value: float) -> str:
    return "%s字符" % fmt_number(value)


def _inherit_result(label: str) -> CheckResult:
    """要求是「同正文」：本项的检查函数只拿到自己的机器值，拿不到正文那一项的要求，判不了。"""
    return CheckResult(
        undetermined=1,
        undetermined_what="项（要求为「同正文」，但没有拿到正文对应检测项的要求）",
        notes=("「%s」要求为「同正文」：按方案里正文对应检测项的要求判定，请对照正文那一项的结论" % label,),
    )


# ---------------------------------------------------------------------------
# 通用扫描：逐段取一个段落属性的有效值
# ---------------------------------------------------------------------------


def _violation(paragraph: Paragraph, *, actual_value: Any, actual_display: str, detail: str, char_start=None, char_end=None) -> Violation:
    return Violation(
        paragraph_index=paragraph.index,
        char_start=char_start,
        char_end=char_end,
        story=MAIN_STORY,
        section_index=paragraph.section_index,
        location_label=location_of(paragraph),
        excerpt=excerpt_of(paragraph),
        actual_value=actual_value,
        actual_display=clip(actual_display, DISPLAY_MAX_CHARS),
        detail=clip(detail, DETAIL_MAX_CHARS),
    )


def _scan_paragraphs(
    picked: list[tuple[ParagraphClass, Paragraph]],
    *,
    actual: Callable[[Paragraph], Actual],
    expected_display: str,
    empty_note: str,
    unknown_what: str = "段的取值判不准",
) -> CheckResult:
    """对 ``picked`` 里的段落逐段取实际值：合规的不记，违规的一段一条记录，判不准的计数（转需人工确认）。
    概况按段数计。"""
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for _item, paragraph in picked:
        ok, value, display = actual(paragraph)
        totals[display] += 1
        if ok is None:
            undetermined += 1
        elif not ok:
            violations.append(
                _violation(paragraph, actual_value=value, actual_display=display, detail="要求%s；本段实际是%s" % (expected_display, display))
            )
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=lambda key: str(key), unit="段"),
        undetermined=undetermined,
        undetermined_what=unknown_what,
        not_applicable_note=None if totals else empty_note,
    )


def _body(document: DocxDocument, results: ClassificationResults) -> list[tuple[ParagraphClass, Paragraph]]:
    return pick(document, body_classes(results))


# ---------------------------------------------------------------------------
# 「字符」的宽度（缇）：段落字号 × 字符网格的微调
# ---------------------------------------------------------------------------


def char_width_twips(document: DocxDocument, paragraph: Paragraph) -> tuple[Optional[float], str]:
    """这个段落里「1 字符」合多少缇 → (宽度, 依据说明)。拿不到字号时为 (None, 原因)。

    依据：**段落自己的字号**（段落标记的有效字号）——MS Word 16 / WPS 实测：文档默认 12 磅、段落 14 磅时 2 字符 = 28 磅，
    与表格检查（``checks_table._char_twips``）同一口径；段落没写字号时才是文档默认字号（``docDefaults`` 的 ``w:sz``）；
    所在节定义了字符网格且带 ``w:charSpace`` 时再乘 ``1 + charSpace / 4096``。
    """
    default_half = document.doc_defaults.run_props.size
    half_points = paragraph.mark_props.size if paragraph.mark_props is not None else None
    if not half_points or half_points <= 0:
        half_points = default_half
    if not half_points or half_points <= 0:
        return None, "文档里没有写字号，只有缇值的缩进没法折算成字符"
    source = "文档默认字号" if default_half and half_points == default_half else "段落字号"
    width = float(half_points * 10)  # 半磅 × 10 = 缇（1 磅 = 2 半磅 = 20 缇）
    basis = "%s %s磅" % (source, fmt_number(half_points / 2))
    section = document.sections[paragraph.section_index] if paragraph.section_index is not None and paragraph.section_index < len(document.sections) else None
    grid = section.doc_grid if section is not None else None
    if grid is not None and grid.type in ("linesAndChars", "snapToChars") and grid.char_space:
        width *= 1 + grid.char_space / 4096
        basis += "×(1+charSpace %d/4096)" % grid.char_space
    return width, basis


def _twips_to_chars(twips: int, document: DocxDocument, paragraph: Paragraph) -> tuple[Optional[float], str]:
    width, basis = char_width_twips(document, paragraph)
    if width is None:
        return None, basis
    return twips / width, basis


# ---------------------------------------------------------------------------
# 对齐方式（正文 / 题注共用，范围不同）
# ---------------------------------------------------------------------------


def _align_check(picked, expected: Any, *, scope_name: str, inherit_label: str = "") -> CheckResult:
    """对齐方式：``expected`` 是 left / center / right / both（目录选项值）；「同正文」判不了。"""
    if expected in ("inherit", None) and inherit_label:
        return _inherit_result(inherit_label)
    if expected not in ("left", "center", "right", "both"):
        return CheckResult(unsupported="对齐方式要求的机器值不是「左对齐 / 居中 / 右对齐 / 两端对齐」之一，暂不支持这种要求写法")
    want = align_key(expected)

    def actual(paragraph: Paragraph) -> Actual:
        key = align_key(paragraph.props.alignment)
        return key == want, {"align": key}, align_display(key)

    return _scan_paragraphs(
        picked,
        actual=actual,
        expected_display=align_display(want),
        empty_note="%s里没有可检查的段落" % scope_name,
    )


def check_body_align(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """正文对齐方式：正文段落的对齐都应是要求的对齐。"""
    return _align_check(_body(document, results), expected, scope_name="正文")


def check_caption_align(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """附表 / 附图标题对齐方式：题注段落的对齐都应是要求的对齐；「同正文」见 :func:`_inherit_result`。"""
    return _align_check(pick(document, caption_classes(results)), expected, scope_name="题注", inherit_label="附表/附图标题对齐方式")


# ---------------------------------------------------------------------------
# 缩进：首行缩进（字符）、左右缩进（字符）、不得缩进
# ---------------------------------------------------------------------------


def _indent_chars(props: ParaProps, chars_attr: str, twips_attr: str) -> tuple[Optional[int], Optional[int]]:
    """某个缩进的有效值 → (百分之一字符, 缇)。字符值有值时以它为准（Word 写入时两个值都写、显示按字符值）。"""
    chars = getattr(props, chars_attr)
    return chars, getattr(props, twips_attr)


def _indent_actual(document: DocxDocument, paragraph: Paragraph, chars: Optional[int], twips: Optional[int], *, hanging: bool = False, name: str) -> Actual:
    """一段缩进的实际值 → (合规与否由调用方按区间判, 机器值, 展示)。"""
    if chars is not None:
        value = chars / 100
        shown = -value if hanging else value  # 悬挂缩进展示成正数（机器值里的字符数是负的）
        display = "%s%s" % (name, chars_display(shown))
        return None, {"chars": value, "twips": twips, "basis": "chars", "hanging": hanging}, display
    if not twips:
        return None, {"chars": 0.0, "twips": 0, "basis": "chars"}, "无%s" % name.strip()
    converted, basis = _twips_to_chars(twips, document, paragraph)
    cm = twips_to_cm(twips)
    shown = "%s%s厘米" % (name, fmt_number(cm) if cm is not None else "?")
    if converted is None:
        return None, {"chars": None, "twips": twips, "basis": None, "hanging": hanging, "note": basis}, shown
    shown = "%s，按%s折合%s" % (shown, basis, chars_display(converted))
    return None, {"chars": converted, "twips": twips, "basis": "twips", "hanging": hanging, "note": basis}, shown


def _first_line_actual(document: DocxDocument, paragraph: Paragraph) -> Actual:
    """首行缩进：有字符值看字符值（首行缩进优先，其次悬挂缩进，悬挂记成负的字符数）；只有缇值时折算。"""
    props = paragraph.props
    if props.first_line_chars is not None:
        return _indent_actual(document, paragraph, props.first_line_chars, props.first_line_indent, name="首行缩进 ")
    if props.hanging_chars is not None:
        return _indent_actual(document, paragraph, -props.hanging_chars, props.hanging_indent, hanging=True, name="悬挂缩进 ")
    if props.first_line_indent:
        return _indent_actual(document, paragraph, None, props.first_line_indent, name="首行缩进 ")
    if props.hanging_indent:
        return _indent_actual(document, paragraph, None, props.hanging_indent, hanging=True, name="悬挂缩进 ")
    return None, {"chars": 0.0, "twips": 0, "basis": "chars"}, "无首行缩进"


def _indent_matches(value: dict, low: float, high: float) -> Optional[bool]:
    if value["chars"] is None:
        return None
    tolerance = TOLERANCE_CHARS if value.get("basis") == "chars" else TOLERANCE_FROM_TWIPS
    # 悬挂缩进的字符值取了负（首行落在左边界左侧），照样与要求的区间比：要求 0 或正数时悬挂不合规
    return _within(value["chars"], low, high, tolerance)


def _indent_check(
    picked, document: DocxDocument, expected: Any, *, expected_display: str, empty_note: str,
    actual_of: Callable[[DocxDocument, Paragraph], Actual],
) -> CheckResult:
    bounds = expected_chars(expected)
    if bounds is None:
        return CheckResult(unsupported="缩进要求的机器值不是字符数或区间，暂不支持这种要求写法")
    low, high = bounds
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for _item, paragraph in picked:
        _ok, value, display = actual_of(document, paragraph)
        ok = _indent_matches(value, low, high)
        totals[display] += 1
        if ok is None:
            undetermined += 1
        elif not ok:
            violations.append(_violation(paragraph, actual_value=value, actual_display=display, detail="要求%s；本段实际是%s" % (expected_display, display)))
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=lambda key: str(key), unit="段"),
        undetermined=undetermined,
        undetermined_what="段的缩进折算不了字符数（判不准）",
        not_applicable_note=None if totals else empty_note,
    )


def _left_actual(document: DocxDocument, paragraph: Paragraph) -> Actual:
    chars, twips = _indent_chars(paragraph.props, "indent_left_chars", "indent_left")
    return _indent_actual(document, paragraph, chars, twips, name="左缩进 ")


def _right_actual(document: DocxDocument, paragraph: Paragraph) -> Actual:
    chars, twips = _indent_chars(paragraph.props, "indent_right_chars", "indent_right")
    return _indent_actual(document, paragraph, chars, twips, name="右缩进 ")


def _indent_expected_display(low: float, high: float, name: str) -> str:
    if low == high:
        return "%s%s" % (name, chars_display(low))
    return "%s%s至%s" % (name, chars_display(low), chars_display(high))


def check_body_first_line_indent(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """正文首行缩进：正文段的首行缩进应是要求的字符数（区间要求按区间判）。"""
    bounds = expected_chars(expected)
    if bounds is None:
        return CheckResult(unsupported="缩进要求的机器值不是字符数或区间，暂不支持这种要求写法")
    return _indent_check(
        _body(document, results), document, expected,
        expected_display=_indent_expected_display(*bounds, "首行缩进 "), empty_note="正文里没有可检查的段落",
        actual_of=_first_line_actual,
    )


def check_indent_left(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """段落左缩进：正文段的左缩进应是要求的字符数；要求 0（目录口径：填 0 表示不检查）不检查。"""
    bounds = expected_chars(expected)
    if bounds is None:
        return CheckResult(unsupported="左缩进要求的机器值不是字符数或区间，暂不支持这种要求写法")
    if bounds == (0.0, 0.0):
        return CheckResult(not_applicable_note="要求为 0（不检查），本项未检查")
    return _indent_check(
        _body(document, results), document, expected,
        expected_display=_indent_expected_display(*bounds, "左缩进 "), empty_note="正文里没有可检查的段落",
        actual_of=_left_actual,
    )


def check_indent_right(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """段落右缩进：正文段的右缩进应是要求的字符数；要求 0（不检查）不检查。"""
    bounds = expected_chars(expected)
    if bounds is None:
        return CheckResult(unsupported="右缩进要求的机器值不是字符数或区间，暂不支持这种要求写法")
    if bounds == (0.0, 0.0):
        return CheckResult(not_applicable_note="要求为 0（不检查），本项未检查")
    return _indent_check(
        _body(document, results), document, expected,
        expected_display=_indent_expected_display(*bounds, "右缩进 "), empty_note="正文里没有可检查的段落",
        actual_of=_right_actual,
    )


def _side_shown(document: DocxDocument, paragraph: Paragraph, chars: Optional[int], twips: Optional[int], name: str) -> tuple[Optional[float], str]:
    """一侧缩进 → (字符数或 None, 展示)。0 缇就是没有缩进，不需要字号。"""
    if chars is not None:
        return chars / 100, "%s%s" % (name, chars_display(chars / 100))
    if not twips:
        return 0.0, "%s0" % name
    converted, _basis = _twips_to_chars(twips, document, paragraph)
    cm = twips_to_cm(twips)
    shown = "%s%s厘米" % (name, fmt_number(cm) if cm is not None else "?")
    if converted is not None:
        shown = "%s（折合%s）" % (shown, chars_display(converted))
    return converted, shown


def _no_indent_actual(document: DocxDocument, paragraph: Paragraph) -> Actual:
    """左右缩进都是 0 才合规；只写了缇值又折算不了字符数时，缇值本身是不是 0 仍然判得出。"""
    props = paragraph.props
    left, left_shown = _side_shown(document, paragraph, props.indent_left_chars, props.indent_left, "左缩进")
    right, right_shown = _side_shown(document, paragraph, props.indent_right_chars, props.indent_right, "右缩进")
    left_zero = (left is not None and abs(left) <= TOLERANCE_NO_INDENT) or (left is None and not props.indent_left)
    right_zero = (right is not None and abs(right) <= TOLERANCE_NO_INDENT) or (right is None and not props.indent_right)
    value = {"left_chars": left, "right_chars": right, "left_twips": props.indent_left, "right_twips": props.indent_right}
    if left_zero and right_zero:
        return True, value, "左右都无缩进"
    return False, value, "%s、%s" % (left_shown, right_shown)


def check_no_indent(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """段落不得缩进：正文段的左右缩进都应是 0（首行缩进不在此项，另有「正文首行缩进」）。"""
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    return _scan_paragraphs(
        _body(document, results),
        actual=lambda paragraph: _no_indent_actual(document, paragraph),
        expected_display="左右缩进都为 0",
        empty_note="正文里没有可检查的段落",
    )


# ---------------------------------------------------------------------------
# 段前段后间距、对齐文档网格、文字方向、大纲级别
# ---------------------------------------------------------------------------


def _spacing_actual(paragraph: Paragraph) -> Actual:
    """段前 / 段后：行值优先（与 Word 一致），其次缇值；自动间距算有。都是 0（或没写）才合规。"""
    props = paragraph.props

    def side(auto: Optional[bool], lines: Optional[int], twips: Optional[int], name: str) -> tuple[float, str]:
        """一侧的间距 → (是否为 0 的量, 展示)。行值有值（哪怕是 0）以它为准，其次缇值；自动间距算有。"""
        if auto:
            return -1.0, "%s自动间距" % name
        if lines is not None:
            return lines / 100, "%s%s行" % (name, fmt_number(lines / 100))
        if twips:
            pt = twips_to_pt(twips)
            return float(twips), "%s%s磅" % (name, fmt_number(pt) if pt is not None else twips)
        return 0.0, ""

    before, before_shown = side(props.space_before_auto, props.space_before_lines, props.space_before, "段前")
    after, after_shown = side(props.space_after_auto, props.space_after_lines, props.space_after, "段后")
    value = {
        "before_twips": props.space_before, "after_twips": props.space_after,
        "before_lines": props.space_before_lines, "after_lines": props.space_after_lines,
        "before_auto": props.space_before_auto, "after_auto": props.space_after_auto,
    }
    if before == 0 and after == 0:
        return True, value, "段前段后都为 0"
    return False, value, "、".join(part for part in (before_shown, after_shown) if part)


def check_body_no_para_spacing(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许正文段前段后间距：正文段的段前、段后都应是 0。"""
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    return _scan_paragraphs(
        _body(document, results),
        actual=_spacing_actual,
        expected_display="段前段后都为 0",
        empty_note="正文里没有可检查的段落",
    )


def check_para_no_para_spacing(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """段落前后不得有间距：按正文段判（与「段落」组的行距同一范围；标题、题注另有各自的检测项）。"""
    return check_body_no_para_spacing(document, results, expected)


def _snap_actual(paragraph: Paragraph) -> Actual:
    if paragraph.props.snap_to_grid is False:
        return False, {"snap_to_grid": False}, "未对齐文档网格"
    return True, {"snap_to_grid": True}, "对齐文档网格"


def check_snap_to_grid(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """段落对齐文档网格：正文段的「对齐到网格」应开启（没写按开启，是 Word 的缺省）。"""
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    return _scan_paragraphs(
        _body(document, results),
        actual=_snap_actual,
        expected_display="对齐文档网格（段落属性「如果定义了文档网格，则对齐到网格」开启）",
        empty_note="正文里没有可检查的段落",
    )


def _direction_key(value: Optional[str]) -> str:
    return (value or "").casefold()


def _direction_actual(document: DocxDocument, paragraph: Paragraph) -> Actual:
    own = _direction_key(paragraph.props.text_direction)
    if not own and paragraph.section_index is not None and paragraph.section_index < len(document.sections):
        own = _direction_key(document.sections[paragraph.section_index].text_direction)
    key = own or "lrtb"
    label = _TEXT_DIRECTIONS.get(key, "其它文字方向（%s）" % own)
    return None, {"text_direction": key}, label


def _direction_check(document: DocxDocument, picked, expected: Any, *, empty_note: str) -> CheckResult:
    want = _direction_key(expected if isinstance(expected, str) else None)
    if want not in _TEXT_DIRECTIONS:
        return CheckResult(unsupported="文字方向要求的机器值不是「横排从左到右 / 竖排从右到左 / 竖排从左到右」之一，暂不支持这种要求写法")

    def actual(paragraph: Paragraph) -> Actual:
        _ok, value, display = _direction_actual(document, paragraph)
        return value["text_direction"] == want, value, display

    return _scan_paragraphs(picked, actual=actual, expected_display=_TEXT_DIRECTIONS[want], empty_note=empty_note)


def check_body_text_direction(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """正文文字方向：正文段的文字方向应是要求的方向（没写按横排从左到右；段落没写沿用所在节的方向）。"""
    return _direction_check(document, _body(document, results), expected, empty_note="正文里没有可检查的段落")


def check_max_outline_level(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """最大大纲级别：正文故事里（封面区、表格之外）任何段落的有效大纲级别都不得超过要求的级别。

    ``expected`` 是 1–9；0 表示不限（目录口径），不检查。大纲级别 9 是「正文文本」，不算越界。
    """
    if not isinstance(expected, int) or isinstance(expected, bool) or expected < 0:
        return CheckResult(unsupported="大纲级别要求的机器值应是不小于 0 的整数（级），暂不支持这种要求写法")
    if expected == 0:
        return CheckResult(not_applicable_note="要求为 0（不限），本项未检查")
    limit = int(expected)
    violations: list[Violation] = []
    seen = 0
    for item in results.main:
        if not item.index or item.in_cover or item.in_table or item.category == COVER:
            continue
        paragraph = document.paragraphs[item.index - 1]
        level = paragraph.props.outline_level
        seen += 1
        if level is None or level >= 9 or level + 1 <= limit:
            continue
        violations.append(
            _violation(
                paragraph,
                actual_value={"outline_level": level + 1},
                actual_display="大纲 %d 级" % (level + 1),
                detail="要求大纲级别不超过 %d 级；本段实际是大纲 %d 级" % (limit, level + 1),
            )
        )
    return CheckResult(
        violations=tuple(violations),
        actual_summary="共 %d 段，超出 %d 级的 %d 段" % (seen, limit, len(violations)),
        not_applicable_note=None if seen else "正文里没有可检查的段落",
    )


# ---------------------------------------------------------------------------
# 空格（只看可见字符）
# ---------------------------------------------------------------------------

#: 算作空格的字符 → 名称。制表符、换行、分页符是记号字符，不在其中。
SPACE_CHARS: dict[str, str] = {" ": "半角空格", "\u00a0": "不换行空格", "\u3000": "全角空格"}
#: 其它罕见的空白（窄不换行空格、各种宽度的空格）：并入「半角空格」一类
_OTHER_SPACES = frozenset("\u202f\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u205f")


def _space_name(ch: str) -> Optional[str]:
    if ch in SPACE_CHARS:
        return SPACE_CHARS[ch]
    return "半角空格" if ch in _OTHER_SPACES else None


def _merge(spans: list[tuple[int, int]]) -> list[list[int]]:
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def check_body_no_spaces(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """正文不得有空格：正文段的可见文字里不应有空格（半角、不换行、全角各算一种）。一段一条记录，每处都报。"""
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    totals: Counter = Counter()
    violations: list[Violation] = []
    for _item, paragraph in _body(document, results):
        found: dict[str, list[tuple[int, int]]] = {}  # 名称 → 每一处的区间（相邻的同名空格并成一处）
        names: dict[str, str] = {}  # 名称 → 代表字符
        count = 0
        run_start = None
        run_name = None
        for offset, ch in enumerate(paragraph.text):
            name = _space_name(ch)
            if name is None:
                if run_name is not None:
                    found.setdefault(run_name, []).append((run_start, offset))
                run_name = None
                continue
            if run_name != name:
                if run_name is not None:
                    found.setdefault(run_name, []).append((run_start, offset))
                run_name, run_start = name, offset
            names.setdefault(name, ch)
            count += 1
        if run_name is not None:
            found.setdefault(run_name, []).append((run_start, len(paragraph.text)))
        if not count:
            totals["无空格"] += 1
            continue
        totals["有空格"] += 1
        spans = {name: _merge(places) for name, places in found.items()}
        char_count = {name: sum(end - start for start, end in places) for name, places in spans.items()}
        order = sorted(spans, key=lambda name: -char_count[name])
        start = min(spans[name][0][0] for name in order)
        end = max(spans[name][-1][1] for name in order)
        names_text = "、".join("%s %d 个" % (name, char_count[name]) for name in order)
        violations.append(
            _violation(
                paragraph,
                actual_value=[{"kind": name, "char": names[name], "chars": char_count[name], "spans": spans[name]} for name in order],
                actual_display=names_text,
                detail="要求正文不得有空格；本段有 %s（共 %d 处）" % (names_text, sum(len(spans[name]) for name in order)),
                char_start=start,
                char_end=end,
            )
        )
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=lambda key: str(key), unit="段"),
        not_applicable_note=None if totals else "正文里没有可检查的段落",
    )


# ---------------------------------------------------------------------------
# 空行、分页符（看正文故事的全部段落）
# ---------------------------------------------------------------------------


def _flow(document: DocxDocument, results: ClassificationResults) -> list[tuple[ParagraphClass, Paragraph]]:
    """正文故事里在正文流中的段落：封面区、表格单元格里、文本框里的都不算。"""
    picked: list[tuple[ParagraphClass, Paragraph]] = []
    for item in results.main:
        if item.index is None or item.in_cover or item.category == COVER or item.in_table:
            continue
        paragraph = document.paragraphs[item.index - 1]
        if paragraph.textbox_id is None:
            picked.append((item, paragraph))
    return picked


def _is_empty_line(paragraph: Paragraph, last_index: Optional[int]) -> bool:
    """空行：没有看得见的文字、没有图形对象、不带分节符（文档最后一段带分节符的空段也算空行）。
    只带分页符 / 分栏符的段落不算空行，由「不允许插入分页符」去报。"""
    if paragraph.visible_text or paragraph.object_indexes:
        return False
    if PAGE_BREAK_CHAR in paragraph.text or COLUMN_BREAK_CHAR in paragraph.text:
        return False
    return not paragraph.ends_section or paragraph.index == last_index


def _empty_line_check(document: DocxDocument, results: ClassificationResults, expected: Any, *, label: str, body_only: bool) -> CheckResult:
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    flow = _flow(document, results)
    last_index = flow[-1][1].index if flow else None
    empty = [paragraph for _item, paragraph in flow if _is_empty_line(paragraph, last_index)]
    empties = {paragraph.index for paragraph in empty}
    # 每个空段前后最近的有字段落（跨过连续的空段）
    texted = [paragraph for _item, paragraph in flow if paragraph.index not in empties]
    categories = {item.index: item.category for item, _paragraph in flow}
    totals: Counter = Counter()
    violations: list[Violation] = []
    for paragraph in (paragraph for _item, paragraph in flow):
        totals["空段落" if paragraph.index in empties else "有内容"] += 1
    for paragraph in empty:
        before = next((p for p in reversed(texted) if p.index < paragraph.index), None)
        after = next((p for p in texted if p.index > paragraph.index), None)
        if body_only and not any(
            p is not None and categories.get(p.index) == BODY for p in (before, after)
        ):
            continue
        where = []
        for neighbor, tail in ((before, "之后"), (after, "之前")):
            if neighbor is None:
                continue
            text = excerpt_of(neighbor)[:20]
            where.append("在%s%s%s" % (location_of(neighbor), "「%s」" % text if text else "（无文字）", tail))
        violations.append(
            _violation(
                paragraph,
                actual_value={"empty_paragraph": True, "before": before.index if before else None, "after": after.index if after else None},
                actual_display="空段落",
                detail="要求%s；%s是空段落（没有文字，也没有图形）" % (label, "、".join(where) if where else "文档里"),
            )
        )
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=lambda key: str(key), unit="段"),
        not_applicable_note=None if flow else "正文里没有可检查的段落",
    )


def check_body_no_empty_lines(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许正文空行：正文段落前后的空段落（看空段前后最近的有字段落，有一个是正文段落就算）。"""
    return _empty_line_check(document, results, expected, label="不允许正文空行", body_only=True)


def check_para_no_empty_lines(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """段落前后不得有空行：正文流里（封面区、表格、文本框之外）任何空段落都算。"""
    return _empty_line_check(document, results, expected, label="段落前后不得有空行", body_only=False)


def check_no_page_break(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许插入分页符：正文故事（含表格内、封面区）任何段落里都不应有手动分页符；一段一条记录。
    「段前分页」是段落属性、分节符是另一类符号，都不计入，只在说明里提一句有多少段设了段前分页。"""
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    violations: list[Violation] = []
    seen = 0
    break_before = 0
    for paragraph in document.paragraphs:
        if paragraph.index is None or paragraph.textbox_id is not None:
            continue
        seen += 1
        if paragraph.props.page_break_before:
            break_before += 1
        count = paragraph.text.count(PAGE_BREAK_CHAR)
        if not count:
            continue
        violations.append(
            _violation(
                paragraph,
                actual_value={"page_breaks": count},
                actual_display="手动分页符 %d 处" % count,
                detail="要求不允许插入分页符；本段有 %d 处手动分页符" % count,
                char_start=paragraph.text.find(PAGE_BREAK_CHAR),
                char_end=paragraph.text.rfind(PAGE_BREAK_CHAR) + 1,
            )
        )
    notes = ("另有 %d 段设置了「段前分页」（段落属性，不是插入的分页符，未计入）" % break_before,) if break_before else ()
    return CheckResult(
        violations=tuple(violations),
        actual_summary="共 %d 段，含手动分页符的 %d 段" % (seen, len(violations)),
        notes=notes,
        not_applicable_note=None if seen else "文档里没有段落",
    )


# ---------------------------------------------------------------------------
# 目录：有没有、目录行距
# ---------------------------------------------------------------------------


def _toc_regions(picked: list[tuple[ParagraphClass, Paragraph]]) -> list[list[Paragraph]]:
    """连续的目录段落并成一片（段序号相邻）。"""
    regions: list[list[Paragraph]] = []
    for _item, paragraph in picked:
        if regions and paragraph.index == regions[-1][-1].index + 1:
            regions[-1].append(paragraph)
        else:
            regions.append([paragraph])
    return regions


def _toc_facts(document: DocxDocument, results: ClassificationResults) -> tuple[list[list[Paragraph]], int]:
    """(可靠目录段落的分片, 低置信目录条目的段数)。"""
    picked = pick(document, toc_classes(results))
    weak = sum(1 for c in results.main if c.category == TOC and c.confidence == LOW)
    return _toc_regions(picked), weak


def check_no_toc(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许设置目录：有可靠归类的目录段落即违规（连续的目录段落并成一片、一片一条记录，定位在片首）。
    没有可靠目录、只有零散的低置信条目时判不准。"""
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    if not any(c.index is not None for c in results.main):
        return CheckResult(not_applicable_note="文档里没有段落")
    regions, weak = _toc_facts(document, results)
    violations: list[Violation] = []
    for region in regions:
        first, last = region[0], region[-1]
        field = any(f.name == "TOC" for paragraph in region for f in paragraph.fields)
        source = "目录域" if field else "目录样式或带页码的目录条目"
        violations.append(
            _violation(
                first,
                actual_value={"toc": True, "paragraphs": len(region), "first": first.index, "last": last.index, "field": field},
                actual_display="有目录（%d 段）" % len(region),
                detail="要求不允许设置目录；检出%s，共 %d 段（%s至%s）" % (source, len(region), location_of(first), location_of(last)),
            )
        )
    return CheckResult(
        violations=tuple(violations),
        actual_summary=("目录 %d 段" % sum(len(region) for region in regions)) if regions else "没有目录",
        undetermined=weak,
        undetermined_what="行像目录条目（前后没有目录，判不准）",
    )


def check_require_toc(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """要求设置目录：有可靠归类的目录段落才通过；没有就是一处违规「缺少目录」；只有低置信条目时判不准。"""
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    if not any(c.index is not None for c in results.main):
        return CheckResult(not_applicable_note="文档里没有段落")
    regions, weak = _toc_facts(document, results)
    count = sum(len(region) for region in regions)
    if regions:
        return CheckResult(actual_summary="目录 %d 段" % count)
    if weak:  # 只有零散的、前后没有目录的条目：说不准是不是手敲的目录
        return CheckResult(
            actual_summary="没有可靠归类的目录",
            undetermined=weak,
            undetermined_what="行像目录条目（前后没有目录，判不准）",
        )
    return CheckResult(
        violations=(
            Violation(
                story=MAIN_STORY,
                location_label="全文",
                actual_value={"toc": False},
                actual_display="缺少目录",
                detail="要求设置目录；未检出目录域、目录样式的段落、目录标题或带页码的目录条目",
            ),
        ),
        actual_summary="没有目录",
        undetermined=weak,
        undetermined_what="行像目录条目（前后没有目录，判不准）",
    )


def _toc_spacing_expected(expected: Any) -> Optional[tuple[float, float]]:
    """目录行距要求的机器值（磅）：正数或 {min, max} 区间 → (下限, 上限)；0 表示沿用段落组行距（不检查）。"""
    if isinstance(expected, dict) and _is_number(expected.get("min")) and _is_number(expected.get("max")):
        return float(expected["min"]), float(expected["max"])
    if _is_number(expected) and expected > 0:
        return float(expected), float(expected)
    return None


def check_toc_line_spacing(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """目录行距：目录段落的行距应是要求的行距。

    要求原文走服务端规范化，得到的是与正文行距同一种机器值（``{rule: single | multiple | exact, …}``，
    如「25磅」→ 固定值 25 磅、「1.5倍行距」→ 1.5 倍），按它判；也接受直接的磅数或磅值区间（按固定值判）。
    机器值 0 表示沿用段落组的行距设置（目录口径），不检查。
    """
    if _is_number(expected) and expected == 0:
        return CheckResult(not_applicable_note="要求为 0（沿用段落组的行距设置），本项未检查")
    if isinstance(expected, dict) and "rule" in expected:
        return _caption_spacing_check(document, results, expected, classes=toc_classes, scope_name="目录")
    bounds = _toc_spacing_expected(expected)
    if bounds is None:
        return CheckResult(unsupported="目录行距要求的机器值应是磅数或区间，暂不支持这种要求写法")
    low, high = bounds
    if low == high:
        return _caption_spacing_check(document, results, {"rule": "exact", "pt": low}, classes=toc_classes, scope_name="目录")
    return _toc_spacing_range(document, results, low, high)


def _toc_spacing_range(document: DocxDocument, results: ClassificationResults, low: float, high: float) -> CheckResult:
    """目录行距是磅值区间：目录段落的固定值应落在区间内。"""
    totals: Counter = Counter()
    violations: list[Violation] = []
    shown = "固定值%s至%s磅" % (fmt_number(low), fmt_number(high))
    for _item, paragraph in pick(document, toc_classes(results)):
        value, display, kind = line_spacing_actual(paragraph.props)
        totals[display] += 1
        if kind == "exact" and low - 0.025 <= float(value["pt"]) <= high + 0.025:
            continue
        violations.append(
            _violation(paragraph, actual_value=value, actual_display=display, detail="目录行距要求%s；本段实际是%s" % (shown, display))
        )
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=lambda key: str(key), unit="段"),
        not_applicable_note=None if totals else "目录里没有可靠归类的段落，没有可检查的对象",
    )


# ---------------------------------------------------------------------------
# 题注：缩进、行距（对齐见上文）
# ---------------------------------------------------------------------------


def check_caption_indent(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """附表 / 附图标题缩进：题注段落的首行缩进应是要求的字符数；「同正文」判不了；填 0 表示不检测。"""
    label = "附表/附图标题缩进"
    if expected in ("inherit", None):
        return _inherit_result(label)
    bounds = expected_chars(expected)
    if bounds is None:
        return CheckResult(unsupported="缩进要求的机器值不是字符数或区间，暂不支持这种要求写法")
    if bounds == (0.0, 0.0):
        return CheckResult(not_applicable_note="要求为 0（不检测），本项未检查")
    return _indent_check(
        pick(document, caption_classes(results)), document, expected,
        expected_display=_indent_expected_display(*bounds, "首行缩进 "), empty_note="文档里没有可靠归类的题注段落，没有可检查的对象",
        actual_of=_first_line_actual,
    )


def _caption_spacing_check(document: DocxDocument, results: ClassificationResults, expected: Any, *, classes, scope_name: str) -> CheckResult:
    want = _expected_spacing(expected)
    if want is None:
        return CheckResult(unsupported="行距要求的机器值不是「单倍 / 倍数 / 固定值」三种之一，暂不支持这种要求写法")
    expected_display = spacing_display(want)
    totals: Counter = Counter()
    violations: list[Violation] = []
    for _item, paragraph in pick(document, classes(results)):
        value, display, kind = line_spacing_actual(paragraph.props)
        totals[display] += 1
        if _spacing_matches(want, value, kind):
            continue
        violations.append(
            _violation(paragraph, actual_value=value, actual_display=display, detail="要求%s；本段实际是%s" % (expected_display, display))
        )
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=lambda key: str(key), unit="段"),
        not_applicable_note=None if totals else "%s里没有可靠归类的段落，没有可检查的对象" % scope_name,
    )


def check_caption_line_spacing(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """附表 / 附图标题行距：题注段落的行距应是要求的单倍 / 倍数 / 固定值（沿用正文字体行距的量取）；「同正文」判不了。"""
    if expected in ("inherit", None):
        return _inherit_result("附表/附图标题行距")
    return _caption_spacing_check(document, results, expected, classes=caption_classes, scope_name="题注")


__all__ = [
    "SPACE_CHARS",
    "align_display",
    "align_key",
    "char_width_twips",
    "check_body_align",
    "check_body_first_line_indent",
    "check_body_no_empty_lines",
    "check_body_no_para_spacing",
    "check_body_no_spaces",
    "check_body_text_direction",
    "check_caption_align",
    "check_caption_indent",
    "check_caption_line_spacing",
    "check_indent_left",
    "check_indent_right",
    "check_max_outline_level",
    "check_no_indent",
    "check_no_page_break",
    "check_no_toc",
    "check_para_no_empty_lines",
    "check_para_no_para_spacing",
    "check_require_toc",
    "check_snap_to_grid",
    "check_toc_line_spacing",
    "expected_chars",
]
