"""表格文字与边框类检查（纯函数，任务 17）：figure 分组下的 18 项。

每个检查函数的签名都是 ``(document, results, expected) -> CheckResult``：输入文档模型、归类结果和要求的机器值
（``CheckItem.value``），输出全部违规 + 实际值概况；不碰数据库、不看等级。落库由 runner 做。

范围与口径：

- **只看正文故事里的表格**（页眉页脚里的表格不查）；表格内文字 = 段落 ``cell`` 不为空的段落，嵌套表格的段落算在
  里层表格的格上（文档模型的约定），里外两层各自成表、各查各的。
- **表格文字类**（字体 / 字号 / 对齐 / 首行缩进 / 行距）按段落判，一段一条违规记录，位置写「表 N 第 R 行第 C 列」
  （嵌套表写「表 N（表 M 内）」）。短于最短检查字数（``min_text_len``，目录默认 2 字）的单元格不参与——
  序号、单个数字这类短文字不查字体字号对齐，免得误报。
- **图表字体 / 图表字号**（``font_names`` / ``size_half_points``）的范围是「图表内」= 表格内文字 + 文本框内文字
  （``textbox_as_figure`` 为真是才含文本框；目录里这一项默认为真，标签写明「已默认纳入」）。
- **表格样式带来的属性按有效格式判**：单元格的底纹、边框、垂直对齐在文档模型里已是「表格样式 → 条件格式 →
  直接格式」合并后的值（``TableCell.shading`` / ``borders`` / ``v_align``，``Table.borders`` 是表格级的）。
- **表格线**（颜色 / 粗细 / 线型）：逐格看四条边。外边线取表格级的那一边；格与格之间的线取表格级的内框线
  （``insideH`` / ``insideV``），除非这一格自己（含条件格式）又写了这一边。合并单元格（横向 ``gridSpan``、
  纵向 ``vMerge``）只在它真正的外沿上有线。一条违规记录 = 一张表，``actual_value`` 按不合规的取值分列。
- **参数型的三项**（``min_text_len`` / ``legacy_skip_font_size`` / ``textbox_as_figure``）自己不产生违规：登记后
  结论是「不适用」并把它的作用写进覆盖说明。引擎调用检查函数时只给本项的要求值、拿不到别的检查项，
  所以它们对别的项的影响目前按目录默认值生效（最短检查字数 2、文本框默认纳入图表、旧口径开关默认关）；
  各检查函数留了同名的关键字参数，runner 以后把方案里的取值传进来即可生效。

「需人工确认」的兜底：字体 / 字号 / 颜色 / 主题色解析不出来、表格线没写粗细、表格截图只能疑似——
没有违规时 ``undetermined > 0`` 由 ``finalize`` 转需人工确认；文档没有表格时由登记表的 ``table_text`` 依赖转需人工确认。
"""

from __future__ import annotations

import re
import weakref
import zipfile
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional

from backend.services.blind_check_docx.classify import ClassificationResults
from backend.services.blind_check_docx.model import MAIN, DocxDocument, Paragraph, RunProps, TableCell
from backend.services.blind_check_docx.segments import build_segments
from backend.services.blind_check_docx.xmlutil import parse_xml, w

from backend.services.blind_check_engine.checks_text import (
    _east_asia_font,
    _expected_fonts,
    _expected_size,
    _expected_spacing,
    _merge_spans,
    _size,
    _spacing_matches,
    _weight_all,
    _weight_east_asia,
    fonts_display,
    spacing_display,
)
from backend.services.blind_check_engine.measure import (
    color_label,
    fmt_number,
    font_key,
    has_cjk_font,
    line_spacing_actual,
    share_summary,
    size_label,
)
from backend.services.blind_check_engine.types import (
    DETAIL_MAX_CHARS,
    DISPLAY_MAX_CHARS,
    MAIN_STORY,
    CheckResult,
    Violation,
    clip,
)

#: 目录里参数型检测项的默认值（引擎还没把方案里的取值传给检查函数时用它）
DEFAULT_MIN_TEXT_LEN = 2
DEFAULT_TEXTBOX_AS_FIGURE = True

_TABLE_SIDES = ("top", "left", "bottom", "right")
_SIDE_NAMES = {"top": "上边线", "left": "左边线", "bottom": "下边线", "right": "右边线", "tl2br": "斜线", "tr2bl": "反斜线"}
_ALIGN_NAMES = {"left": "左对齐", "center": "居中", "right": "右对齐", "both": "两端对齐", "distribute": "分散对齐"}
_VALIGN_NAMES = {"top": "顶端对齐", "center": "居中", "bottom": "底端对齐", "both": "两端对齐"}


@dataclass(frozen=True)
class Unit:
    """一个受检对象：表格里的一格（或一个文本框）。``paragraphs`` 是它的段落。"""

    label: str
    paragraphs: tuple[Paragraph, ...]
    cell: Optional[TableCell] = None
    textbox_id: Optional[int] = None


def main_tables(document: DocxDocument) -> tuple[Any, ...]:
    """正文故事里的表格（按表格序号）。"""
    return tuple(table for table in document.tables if table.story == MAIN)


def table_name(table: Any) -> str:
    """「表 3」；嵌套表写「表 5（表 4 内）」。"""
    name = "表 %d" % table.index
    if table.parent_table_index is not None:
        name += "（表 %d 内）" % table.parent_table_index
    return name


def cell_name(cell: TableCell) -> str:
    """「表 3 第 2 行第 4 列」；横向合并的格写「第 2–3 列」，纵向合并的延续格加「（合并）」。"""
    columns = "%d" % (cell.grid_col_start + 1)
    if cell.grid_span > 1:
        columns = "%d–%d" % (cell.grid_col_start + 1, cell.grid_col_start + cell.grid_span)
    name = "%s 第 %d 行第 %s 列" % (table_name(cell.table), cell.row_index + 1, columns)
    if cell.v_merge == "continue":
        name += "（纵向合并的延续格）"
    return name


def unit_label(unit: Unit) -> str:
    if unit.cell is not None:
        return cell_name(unit.cell)
    return "文本框 %d" % unit.textbox_id if unit.textbox_id is not None else "文本框"


def _text_of(paragraphs: Iterable[Paragraph]) -> str:
    return "".join(paragraph.visible_text for paragraph in paragraphs).strip()


def _in_cover(results: ClassificationResults, paragraph: Paragraph) -> bool:
    """这段在不在封面区（按归类结果的 ``in_cover``；非正文故事的段落按它在归类里的标记）。"""
    if results is None:
        return False
    if paragraph.index is not None and 1 <= paragraph.index <= len(results.main):
        return results.main[paragraph.index - 1].in_cover
    return any(item.story == paragraph.story and item.in_cover for item in results.others)


def cell_units(document: DocxDocument, results: ClassificationResults = None, *, min_text_len: int = DEFAULT_MIN_TEXT_LEN) -> list[Unit]:
    """有足够文字的单元格（含嵌套表格的格），按文档顺序。短于 ``min_text_len`` 个字的格不参与；
    封面区里的段落不参与（与任务 12 的图表范围一致）。"""
    units: list[Unit] = []
    for table in main_tables(document):
        for row in table.rows:
            for cell in row.cells:
                paragraphs = tuple(p for p in cell.paragraphs if not _in_cover(results, p))
                if len(_text_of(paragraphs)) >= max(0, min_text_len):
                    units.append(Unit(cell_name(cell), paragraphs, cell=cell))
    return units


def textbox_units(
    document: DocxDocument, results: ClassificationResults = None, *, min_text_len: int = DEFAULT_MIN_TEXT_LEN
) -> list[Unit]:
    """锚在正文故事里的文本框（框中框的锚点在外层框上，按外层框的故事算），文字够长的才参与；封面区里的不参与。"""
    units: list[Unit] = []
    for box in document.textboxes:
        if box.story != MAIN:
            continue
        paragraphs = tuple(p for p in box.paragraphs if not _in_cover(results, p))
        if len(_text_of(paragraphs)) >= max(0, min_text_len):
            units.append(Unit("文本框 %d" % box.id, paragraphs, textbox_id=box.id))
    return units


def figure_units(
    document: DocxDocument, results: ClassificationResults, *, min_text_len: int = DEFAULT_MIN_TEXT_LEN,
    include_textbox: bool = DEFAULT_TEXTBOX_AS_FIGURE,
) -> list[Unit]:
    """「图表内」的文字：表格里的格 + （可选）文本框。"""
    units = cell_units(document, results, min_text_len=min_text_len)
    if include_textbox:
        units.extend(textbox_units(document, results, min_text_len=min_text_len))
    return units


def _violation(unit: Unit, paragraph: Paragraph, **fields: Any) -> Violation:
    """表格类违规记录：段序号与故事跟段落走（批注按段落定位），位置写表 / 格。"""
    return Violation(
        paragraph_index=paragraph.index,
        story=paragraph.story,
        section_index=paragraph.section_index,
        location_label=unit.label,
        excerpt=clip(" ".join(paragraph.visible_text.split()), 500),
        **fields,
    )


def _cells(table: Any) -> Iterator[TableCell]:
    for row in table.rows:
        for cell in row.cells:
            yield cell


def _first_paragraph(cell: TableCell) -> Optional[Paragraph]:
    return cell.paragraphs[0] if cell.paragraphs else None


def _cell_violation(cell: TableCell, **fields: Any) -> Violation:
    """按格定位的违规记录：段序号跟格里的第一段走（批注按段落定位），位置写表 / 格。"""
    paragraph = _first_paragraph(cell)
    return Violation(
        paragraph_index=paragraph.index if paragraph is not None else None,
        story=paragraph.story if paragraph is not None else MAIN_STORY,
        section_index=paragraph.section_index if paragraph is not None else None,
        location_label=cell_name(cell),
        excerpt=clip(" ".join(paragraph.visible_text.split()), 500) if paragraph is not None else "",
        **fields,
    )


# ---------------------------------------------------------------------------
# 表格样式的条件格式：文档模型没解析出来时的兜底
# ---------------------------------------------------------------------------

_UNPARSED_CONDITIONALS: "weakref.WeakKeyDictionary[DocxDocument, dict[str, set[str]]]" = weakref.WeakKeyDictionary()


def unparsed_conditionals(document: DocxDocument) -> dict[str, set[str]]:
    """表格样式里写了、但文档模型没能合并进单元格的条件格式：{样式 id: {条件类型}}。

    文档模型解析 ``w:tblStylePr`` 时认的属性名与 OOXML 规定的不一致（规定是 ``w:type``，它读的是 ``w:val``），
    真实文档里的条件格式（首行底纹、隔行底纹、条件边框……）目前都不会进 ``TableCell`` 的有效值。
    这里直接读一遍 styles.xml，只为知道「哪些样式有条件格式没算进去」——有的话，依赖它的检查项
    没查出违规也不判通过，而是落「需人工确认」。文档模型修好后这张表自然为空，兜底不再触发。
    """
    cached = _UNPARSED_CONDITIONALS.get(document)
    if cached is not None:
        return cached
    found: dict[str, set[str]] = {}
    styles = document.styles
    if styles is not None and document.path:
        try:
            with zipfile.ZipFile(document.path) as archive:
                root = parse_xml(archive.read("word/styles.xml"), part="word/styles.xml", path=document.path)
        except Exception:  # 读不到就当没有（文档模型已经加载成功过一次，这里只是补充信息）
            root = None
        if root is not None:
            for style in root:
                style_id = style.get(w("styleId"))
                definition = styles.get(style_id) if style_id else None
                if definition is None:
                    continue
                types = {child.get(w("type")) for child in style if child.tag == w("tblStylePr")} - {None}
                missing = types - set(definition.conditional)
                if missing:
                    found[style_id] = missing
    _UNPARSED_CONDITIONALS[document] = found
    return found


def cell_conditionals_unresolved(document: DocxDocument, cell: TableCell) -> bool:
    """这一格命中的表格样式条件格式里，有没有文档模型没算进去的。"""
    missing = unparsed_conditionals(document)
    if not missing:
        return False
    chain = document.styles.chain(cell.table.style_id) if document.styles is not None else ()
    wanted = {"wholeTable", *cell.conditionals}
    return any(definition.style_id in missing and missing[definition.style_id] & wanted for definition in chain)


def _unresolved_note(count: int, what: str) -> str:
    return (
        "有 %d %s的表格样式条件格式（首行 / 隔行底纹、条件边框等）没能从样式里读出来（文档模型解析 w:tblStylePr 时"
        "认的属性名与规定不符）；这部分需人工确认" % (count, what)
    )


# ---------------------------------------------------------------------------
# 单元格底色（不允许表格单元格涂色）
# ---------------------------------------------------------------------------

WHITE = "FFFFFF"


def check_no_cell_color(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许表格单元格涂色：单元格的有效底纹（表格样式 → 条件格式 → 直接格式）不应有看得见的填充色。

    填成纯白（FFFFFF）与不填在纸上看不出区别，按不涂色计；主题色算不出 RGB 时判不准。
    一格一条违规记录；条件格式没读出来的单元格记进 ``undetermined``。
    """
    if expected is not True:
        return CheckResult(unsupported="开关要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    violations: list[Violation] = []
    undetermined = white = shaded = 0
    for table in main_tables(document):
        for cell in _cells(table):
            if cell_conditionals_unresolved(document, cell):
                undetermined += 1
                continue
            shading = cell.shading
            if shading is None or shading.val in (None, "nil"):
                continue
            shaded += 1
            if shading.fill is None:
                if shading.theme_fill:
                    undetermined += 1
                continue
            if shading.fill.upper() == WHITE:
                white += 1
                continue
            violations.append(_cell_violation(
                cell, actual_value={"fill": shading.fill.upper(), "pattern": shading.val},
                actual_display=color_label("rgb", shading.fill.upper()),
                detail=clip("不允许单元格涂色；本格填了%s" % color_label("rgb", shading.fill.upper()), DETAIL_MAX_CHARS),
            ))
    if not shaded and not undetermined:
        return CheckResult(not_applicable_note="表格里没有设置了底纹的单元格，没有可检查的对象")
    notes = ["另有 %d 个格填了纯白（FFFFFF），打印出来与不填没有区别，按不涂色计" % white] if white else []
    if undetermined:
        notes.append(_unresolved_note(undetermined, "个单元格命中的"))
    return CheckResult(
        violations=tuple(violations), actual_summary="设了底纹的单元格 %d 个，其中涂色 %d 个" % (shaded, len(violations)),
        notes=tuple(notes), undetermined=undetermined, undetermined_what="个单元格的底纹",
    )


# ---------------------------------------------------------------------------
# 通用扫描：对受检对象的每个段落，按文字片段统计某个字符属性的取值（写法同 checks_text._scan）
# ---------------------------------------------------------------------------

Attr = Callable[[RunProps], Optional[tuple[Any, str]]]
Weight = Callable[[str, RunProps], tuple[int, int, int]]


def _scan_units(
    units: list[Unit], *, attr: Attr, weight: Weight, accept: Callable[[Any, Unit], bool], expected_display: str,
    value_of: Callable[[Any, str, int], dict], unknown_what: str, empty_note: str,
) -> CheckResult:
    """逐段扫描 ``units`` 里的段落：``attr`` 给出 (比较键, 展示名)，``accept(key, unit)`` 判合规。

    一段一条违规记录，每处都报（``actual_value`` 按不合规的取值分列，带字数与每一处的字符区间 ``spans``）。
    判不准的字数记进 ``undetermined``；一个字符都没量到时落「不适用」。
    """
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for unit in units:
        for paragraph in unit.paragraphs:
            bad: Counter = Counter()
            bad_values: dict[Any, str] = {}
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
                if accept(key, unit):
                    continue
                bad[key] += count
                bad_values.setdefault(key, display)
                span_start, span_end = segment.char_start + first, segment.char_start + last
                bad_spans.setdefault(key, []).append((span_start, span_end))
                start = span_start if start is None else min(start, span_start)
                end = span_end if end is None else max(end, span_end)
            if not bad:
                continue
            order = sorted(bad_values, key=lambda key: -bad[key])
            places = {key: _merge_spans(bad_spans[key]) for key in order}
            names = "、".join("%s %d 字" % (bad_values[key], bad[key]) for key in order)
            total_bad = sum(bad.values())
            place_count = sum(len(spans) for spans in places.values())
            how_many = "本段有 %d 处、共 %d 个字" % (place_count, total_bad) if place_count > 1 else "本段有 %d 个字" % total_bad
            violations.append(
                _violation(
                    unit, paragraph, char_start=start, char_end=end,
                    actual_value=[{**value_of(key, bad_values[key], bad[key]), "spans": places[key]} for key in order],
                    actual_display=clip(names, DISPLAY_MAX_CHARS),
                    detail=clip("要求%s；%s不是：%s" % (expected_display, how_many, names), DETAIL_MAX_CHARS),
                )
            )
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=lambda key: "未识别" if key is None else str(key), unit="字"),
        undetermined=undetermined,
        undetermined_what=unknown_what,
        not_applicable_note=None if totals else empty_note,
    )


def _font_counts(units: list[Unit], attr: Attr, weight: Weight) -> dict[Any, Counter]:
    """每个表格里各取值的字数：{表格序号: {比较键: 字数}}（判不准的记在 None 下）。"""
    counts: dict[Any, Counter] = {}
    for unit in units:
        if unit.cell is None:
            continue
        table_counts = counts.setdefault(unit.cell.table.index, Counter())
        for paragraph in unit.paragraphs:
            for segment in build_segments(paragraph):
                value = attr(segment.run_props)
                chars, _first, _last = weight(segment.text, segment.run_props)
                table_counts[None if value is None else value[0]] += chars
    return counts


def _dominant(table_counts: Counter) -> Optional[Any]:
    known = {key: count for key, count in table_counts.items() if key is not None}
    if not known:
        return None
    return max(known, key=lambda key: known[key])


# ---------------------------------------------------------------------------
# 图表字体 / 图表字号、表内字体 / 字号统一
# ---------------------------------------------------------------------------


def check_figure_font(
    document: DocxDocument, results: ClassificationResults, expected: Any, *, min_text_len: int = DEFAULT_MIN_TEXT_LEN,
    include_textbox: bool = DEFAULT_TEXTBOX_AS_FIGURE,
) -> CheckResult:
    """图表字体：图表内（表格单元格 + 文本框）用东亚字体显示的文字都应在要求的字体里。"""
    names = _expected_fonts(expected)
    if names is None:
        return CheckResult(unsupported="字体要求的机器值不是字体名列表，暂不支持这种要求写法")
    if not has_cjk_font(names):
        return CheckResult(unsupported="要求里只有西文字体名（%s）：只按东亚字体判，请补写中文字体后重新发起" % fonts_display(names))
    allowed = {font_key(name) for name in names}
    return _scan_units(
        figure_units(document, results, min_text_len=min_text_len, include_textbox=include_textbox),
        attr=_east_asia_font, weight=_weight_east_asia, accept=lambda key, _unit: key in allowed,
        expected_display=fonts_display(names), value_of=lambda _key, display, count: {"font": display, "chars": count},
        unknown_what="个字的字体解析不出来", empty_note="图表内（表格、文本框）没有用东亚字体显示的文字，没有可检查的对象",
    )


def check_figure_size(
    document: DocxDocument, results: ClassificationResults, expected: Any, *, min_text_len: int = DEFAULT_MIN_TEXT_LEN,
    include_textbox: bool = DEFAULT_TEXTBOX_AS_FIGURE,
) -> CheckResult:
    """图表字号：图表内（表格单元格 + 文本框）的每个可见字符都应是要求的字号。"""
    size = _expected_size(expected)
    if size is None:
        return CheckResult(unsupported="字号要求的机器值不是半磅值，暂不支持这种要求写法")
    return _scan_units(
        figure_units(document, results, min_text_len=min_text_len, include_textbox=include_textbox),
        attr=_size, weight=_weight_all, accept=lambda key, _unit: key == size,
        expected_display=size_label(size), value_of=lambda key, _display, count: {"half_points": key, "chars": count},
        unknown_what="个字的字号解析不出来", empty_note="图表内（表格、文本框）没有文字，没有可检查的对象",
    )


def _uniform_check(
    units: list[Unit], *, attr: Attr, weight: Weight, value_of: Callable[[Any, str, int], dict], what: str
) -> CheckResult:
    """表内统一：每张表里按字数最多的取值为基准，别的取值算违规（判不准的字只计数、不当基准）。"""
    dominant = {index: _dominant(table_counts) for index, table_counts in _font_counts(units, attr, weight).items()}
    return _scan_units(
        units, attr=attr, weight=weight,
        accept=lambda key, unit: key == dominant.get(unit.cell.table.index if unit.cell is not None else None),
        expected_display="表内%s统一（以字数最多的%s为准）" % (what, what),
        value_of=value_of, unknown_what="个字的%s解析不出来" % what,
        empty_note="表格里没有可比较的%s，没有可检查的对象" % what,
    )


def check_table_font_uniform(document: DocxDocument, results: ClassificationResults, expected: Any, *, min_text_len: int = DEFAULT_MIN_TEXT_LEN) -> CheckResult:
    """表格文字字体（``table_font_check``）：逐格校验，每张表里的东亚字体应统一（以字数最多的为准）。"""
    if expected is not True:
        return CheckResult(unsupported="开关要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    return _uniform_check(
        cell_units(document, results, min_text_len=min_text_len), attr=_east_asia_font, weight=_weight_east_asia,
        value_of=lambda _key, display, count: {"font": display, "chars": count}, what="字体",
    )


def check_table_size_uniform(document: DocxDocument, results: ClassificationResults, expected: Any, *, min_text_len: int = DEFAULT_MIN_TEXT_LEN) -> CheckResult:
    """表格文字字号（``table_size_check``）：逐格校验，每张表里的字号应统一（以字数最多的为准）。"""
    if expected is not True:
        return CheckResult(unsupported="开关要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    return _uniform_check(
        cell_units(document, results, min_text_len=min_text_len), attr=_size, weight=_weight_all,
        value_of=lambda key, _display, count: {"half_points": key, "chars": count}, what="字号",
    )


# ---------------------------------------------------------------------------
# 表格文字对齐 / 首行缩进 / 行距 / 单元格垂直对齐
# ---------------------------------------------------------------------------

#: 对齐方式的有效值归一：没写按 Word 缺省左对齐；start / end 是逻辑写法（从左到右的段落里就是左 / 右）
_ALIGN_EFFECTIVE = {"left": "left", "start": "left", "center": "center", "right": "right", "end": "right", "both": "both"}


def _expected_choice(expected: Any, choices: tuple[str, ...], names: Mapping[str, str], what: str) -> Optional[str]:
    """枚举要求的机器值：必须在 ``choices`` 里，否则返回 None（暂不支持）。"""
    if isinstance(expected, str) and expected in choices:
        return expected
    if isinstance(expected, str) and expected in names and names[expected] in choices:
        return names[expected]
    return None


def check_table_text_align(
    document: DocxDocument, results: ClassificationResults, expected: Any, *, min_text_len: int = DEFAULT_MIN_TEXT_LEN
) -> CheckResult:
    """表格文字对齐：表格内每个段落的有效对齐方式（``w:jc``，含表格样式带来的）应是要求的那种；没写的按左对齐。"""
    want = _expected_choice(expected, ("left", "center", "right", "both"), _ALIGN_NAMES, "对齐方式")
    if want is None:
        return CheckResult(unsupported="对齐方式要求的机器值应为 left / center / right / both，暂不支持这种要求写法")
    totals: Counter = Counter()
    violations: list[Violation] = []
    for unit in cell_units(document, results, min_text_len=min_text_len):
        for paragraph in unit.paragraphs:
            actual = _ALIGN_EFFECTIVE.get(paragraph.props.alignment or "left")
            if actual is None:
                totals[paragraph.props.alignment] += 1
                violations.append(_violation(
                    unit, paragraph, actual_value={"align": paragraph.props.alignment},
                    actual_display="%s（%s）" % (_ALIGN_NAMES.get(paragraph.props.alignment, "其他对齐方式"), paragraph.props.alignment),
                    detail=clip("要求%s；本段实际是%s" % (_ALIGN_NAMES[want], paragraph.props.alignment), DETAIL_MAX_CHARS),
                ))
                continue
            implicit = paragraph.props.alignment is None
            totals[_ALIGN_NAMES[actual] + ("（未显式设置）" if implicit else "")] += 1
            if actual == want:
                continue
            violations.append(_violation(
                unit, paragraph, actual_value={"align": actual},
                actual_display=_ALIGN_NAMES[actual] + ("（未显式设置）" if implicit else ""),
                detail=clip("要求%s；本段实际是%s%s" % (_ALIGN_NAMES[want], _ALIGN_NAMES[actual], "（未显式设置，按左对齐）" if implicit else ""), DETAIL_MAX_CHARS),
            ))
    return _paragraph_result(violations, totals, "表格里没有文字，没有可检查的对象")


def _paragraph_result(violations: list[Violation], totals: Counter, empty_note: str) -> CheckResult:
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=lambda key: str(key), unit="段"),
        not_applicable_note=None if totals else empty_note,
    )


def _char_twips(paragraph: Paragraph) -> float:
    """一个「字符」单位是多少 twip：按段落标记的有效字号（没写按文档默认值，再没有按四号）。"""
    size = paragraph.mark_props.size if paragraph.mark_props is not None else None
    if size is None:
        sizes = [segment.run_props.size for segment in build_segments(paragraph) if segment.run_props.size]
        size = sizes[0] if sizes else None
    return float(size) / 2 * 20 if size else 14.0 * 20


def first_line_chars(paragraph: Paragraph) -> tuple[float, bool]:
    """段落首行缩进折成「字符」数 → (字符数, 是否显式设置)。悬挂缩进的首行不缩进；字符单位优先于长度单位。"""
    props = paragraph.props
    if props.first_line_chars is not None:
        return props.first_line_chars / 100, True
    if props.hanging_chars is not None:
        return 0.0, True
    if props.first_line_indent is not None:
        if props.first_line_indent <= 0:
            return 0.0, True
        return props.first_line_indent / _char_twips(paragraph), True
    if props.hanging_indent is not None:
        return 0.0, True
    return 0.0, False


def _within(want: dict, value: float, tolerance: float) -> bool:
    return want["min"] - tolerance <= value <= want["max"] + tolerance


def check_table_first_indent(
    document: DocxDocument, results: ClassificationResults, expected: Any, *, min_text_len: int = DEFAULT_MIN_TEXT_LEN
) -> CheckResult:
    """表格文字首行缩进：表格内每个段落的首行缩进应是要求的字符数（或落在要求的区间内）；要求 0 = 不缩进。"""
    want = _number_requirement(expected)
    if want is None:
        return CheckResult(unsupported="首行缩进要求的机器值应是字符数（或区间），暂不支持这种要求写法")
    want_display = _number_display(want, "字符") + ("（不缩进）" if want["max"] == 0 else "")
    totals: Counter = Counter()
    violations: list[Violation] = []
    for unit in cell_units(document, results, min_text_len=min_text_len):
        for paragraph in unit.paragraphs:
            chars, explicit = first_line_chars(paragraph)
            display = fmt_number(round(chars, 2)) + "字符" + ("" if explicit else "（未显式设置）")
            totals[display] += 1
            if _within(want, chars, 0.05):
                continue
            violations.append(_violation(
                unit, paragraph, actual_value={"chars": round(chars, 2)},
                actual_display=display,
                detail=clip("要求首行缩进%s；本段实际是%s" % (want_display, display), DETAIL_MAX_CHARS),
            ))
    return _paragraph_result(violations, totals, "表格里没有文字，没有可检查的对象")


def _number_requirement(expected: Any) -> Optional[dict]:
    """数值 / 区间要求的机器值 → {"min", "max"}（非负）；不是就返回 None。"""
    if isinstance(expected, bool):
        return None
    if isinstance(expected, (int, float)) and expected >= 0:
        return {"min": float(expected), "max": float(expected)}
    if isinstance(expected, dict) and _is_number(expected.get("min")) and _is_number(expected.get("max")):
        return {"min": float(expected["min"]), "max": float(expected["max"])}
    return None


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _number_display(want: dict, unit: str) -> str:
    if want["min"] == want["max"]:
        return "%s%s" % (fmt_number(want["min"]), unit)
    return "%s–%s%s" % (fmt_number(want["min"]), fmt_number(want["max"]), unit)


def check_table_line_spacing(
    document: DocxDocument, results: ClassificationResults, expected: Any, *, min_text_len: int = DEFAULT_MIN_TEXT_LEN
) -> CheckResult:
    """图表文字行距：表格内每个段落的有效行距应是要求的单倍 / 倍数 / 固定值（没写的按单倍）。"""
    want = _expected_spacing(expected)
    if want is None:
        return CheckResult(unsupported="行距要求的机器值不是「单倍 / 倍数 / 固定值」三种之一，暂不支持这种要求写法")
    totals: Counter = Counter()
    violations: list[Violation] = []
    for unit in cell_units(document, results, min_text_len=min_text_len):
        for paragraph in unit.paragraphs:
            value, display, kind = line_spacing_actual(paragraph.props)
            totals[display] += 1
            if _spacing_matches(want, value, kind):
                continue
            violations.append(_violation(
                unit, paragraph, actual_value=value, actual_display=display,
                detail=clip("要求%s；本段实际是%s" % (spacing_display(want), display), DETAIL_MAX_CHARS),
            ))
    return _paragraph_result(violations, totals, "表格里没有文字，没有可检查的对象")


#: 单元格垂直对齐的有效值：没写按 Word 缺省顶端对齐
_VALIGN_EFFECTIVE = {"top": "top", "center": "center", "bottom": "bottom"}


def check_cell_valign(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """单元格垂直对齐：有文字的单元格的有效垂直对齐（含表格样式条件格式带来的）应是要求的那种；没写的按顶端对齐。

    纵向合并的延续格跟着起始格走，不单独判。
    """
    want = _expected_choice(expected, ("top", "center", "bottom"), _VALIGN_NAMES, "垂直对齐方式")
    if want is None:
        return CheckResult(unsupported="垂直对齐方式要求的机器值应为 top / center / bottom，暂不支持这种要求写法")
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for unit in cell_units(document, results, min_text_len=1):
        cell = unit.cell
        if cell is None or cell.v_merge == "continue":
            continue
        if cell_conditionals_unresolved(document, cell):
            undetermined += 1
            continue
        actual = cell.v_align or "top"
        implicit = cell.v_align is None
        display = _VALIGN_NAMES.get(actual, "%s（%s）" % ("其他垂直对齐方式", actual)) + ("（未显式设置）" if implicit else "")
        totals[display] += 1
        if actual == want:
            continue
        paragraph = next((p for p in unit.paragraphs if p.visible_text.strip()), unit.paragraphs[0])
        violations.append(_violation(
            unit, paragraph, actual_value={"valign": cell.v_align}, actual_display=display,
            detail=clip("要求%s；本格实际是%s%s" % (_VALIGN_NAMES[want], _VALIGN_NAMES.get(actual, actual), "（未显式设置，按顶端对齐）" if implicit else ""), DETAIL_MAX_CHARS),
        ))
    result = _paragraph_result(violations, totals, "表格里没有有文字的单元格，没有可检查的对象")
    if undetermined:
        result = CheckResult(
            violations=result.violations, actual_summary=result.actual_summary,
            notes=result.notes + (_unresolved_note(undetermined, "个有文字的单元格命中的"),),
            undetermined=undetermined, undetermined_what="个单元格的垂直对齐",
        )
    return result


# ---------------------------------------------------------------------------
# 表格线：颜色 / 粗细 / 线型（逐格看四条边，一张表一条违规记录）
# ---------------------------------------------------------------------------


def _continued_below(cell: TableCell) -> bool:
    """这一格下面紧挨着的格是不是它纵向合并的延续格（是的话这一格的下沿不是一条线）。"""
    rows = cell.table.rows
    below = cell.table.cell_at(cell.row_index + 1, cell.grid_col_start) if cell.row_index + 1 < len(rows) else None
    return below is not None and below.v_merge == "continue" and below.merge_origin is cell


def _own_edge(cell: TableCell, side: str) -> Optional[Border]:
    """这一格自己（直接格式或条件格式）写的某一边；没写返回 None（沿用表格级的）。

    文档模型把表格级的那一边垫在每格的 ``borders`` 里，分不出是格子自己写的还是垫底的：与表格级那一边
    相等就当没写。
    """
    own = getattr(cell.borders, side, None) if cell.borders is not None else None
    if own is None:
        return None
    table_edge = getattr(cell.table.borders, side, None) if cell.table.borders is not None else None
    return None if table_edge is not None and own == table_edge else own


def cell_edges(cell: TableCell) -> dict[tuple, tuple[Border, bool, str]]:
    """这一格四周真正画出来的线：{线的位置: (线, 是不是格子自己写的, 边名)}。

    外沿取表格级的外边线，格与格之间取表格级的内框线，格子自己写了的这一边优先；合并单元格只在它真正的
    外沿上有线。线的位置：横线 ("h", 行界线号, 起始列, 结束列)、竖线 ("v", 行号, 列界线号)、斜线各一条——
    相邻两格共用的一条线位置相同，扫描时按位置合并，一条线只算一处。
    """
    table = cell.table
    borders = table.borders
    outer = (lambda side: getattr(borders, side, None) if borders is not None else None)  # noqa: E731
    inner = (lambda side: getattr(borders, "inside_" + side, None) if borders is not None else None)  # noqa: E731
    last_row, last_column = len(table.rows) - 1, table.column_count - 1
    first, last = cell.grid_col_start, cell.grid_col_start + cell.grid_span - 1
    edges: dict[tuple, tuple[Border, bool, str]] = {}

    def put(key: tuple, own: Optional[Border], fallback: Optional[Border], side: str) -> None:
        border = own if own is not None else fallback
        if border is not None:
            edges[key] = (border, own is not None, side)

    if cell.v_merge != "continue":
        put(("h", cell.row_index, first, last), _own_edge(cell, "top"), outer("top") if cell.row_index == 0 else inner("h"), "top")
    if not _continued_below(cell):
        put(("h", cell.row_index + 1, first, last), _own_edge(cell, "bottom"), outer("bottom") if cell.row_index == last_row else inner("h"), "bottom")
    put(("v", cell.row_index, first), _own_edge(cell, "left"), outer("left") if first == 0 else inner("v"), "left")
    put(("v", cell.row_index, last + 1), _own_edge(cell, "right"), outer("right") if last == last_column else inner("v"), "right")
    for side in ("tl2br", "tr2bl"):
        put((side, cell.row_index, first), _own_edge(cell, side), None, side)
    return edges


def border_color(border: Border) -> tuple[str, Optional[str]]:
    """表格线颜色的判定：("auto" | "black" | "rgb" | "unknown", RGB)。没写颜色按自动（黑）。"""
    if border.color is None:
        return ("unknown", None) if border.theme_color else ("auto", None)
    return ("black", border.color.upper()) if border.color.upper() == "000000" else ("rgb", border.color.upper())


def _border_scan(document: DocxDocument, judge: Callable[[Border], tuple[bool, Optional[dict], Optional[str], bool]]) -> CheckResult:
    """逐表逐格逐边扫描：``judge`` 返回 (是否违规, 机器值, 展示, 是否判不准)。一张表一条违规记录。"""
    violations: list[Violation] = []
    bad_totals: list[int] = []  # 每张违规表不符合的线数（actual_value 里每种取值只列前 8 处，总数另记）
    undetermined = 0
    visible = 0
    unresolved = 0
    for table in main_tables(document):
        bad: dict[str, dict] = {}
        bad_counts: Counter = Counter()
        table_bad_total = 0
        first_cell: Optional[TableCell] = None
        lines: dict[tuple, tuple[TableCell, Border, bool, str]] = {}
        for cell in _cells(table):
            if cell_conditionals_unresolved(document, cell):
                unresolved += 1
                continue
            for key, (border, own, side) in cell_edges(cell).items():
                seen = lines.get(key)
                if seen is None or (own and not seen[2]):  # 同一条线：格子自己写的优先于表格级垫底的
                    lines[key] = (cell, border, own, side)
        for cell, border, _own, side in lines.values():
            if not border.is_visible:
                continue
            visible += 1
            is_bad, value, display, unknown = judge(border)
            if unknown:
                undetermined += 1
            elif is_bad and value is not None and display is not None:
                key = display
                bad.setdefault(key, {**value, "sides": []})
                bad[key]["sides"].append("%s%s" % (cell_name(cell), _SIDE_NAMES.get(side, side)))
                bad_counts[key] += 1
                table_bad_total += 1
                first_cell = first_cell or cell
        if bad:
            order = sorted(bad, key=lambda key: -bad_counts[key])
            names = "、".join("%s %d 处" % (key, bad_counts[key]) for key in order)
            paragraph = _first_paragraph(first_cell) if first_cell is not None else None
            bad_totals.append(table_bad_total)
            violations.append(Violation(
                paragraph_index=paragraph.index if paragraph is not None else None,
                story=paragraph.story if paragraph is not None else MAIN_STORY,
                section_index=paragraph.section_index if paragraph is not None else None,
                location_label=table_name(table),
                excerpt=clip(" ".join(paragraph.visible_text.split()), 500) if paragraph is not None else "",
                actual_value=[{**bad[key], "sides": bad[key]["sides"][:8]} for key in order],
                actual_display=clip(names, DISPLAY_MAX_CHARS),
                detail=clip("本表有 %d 处表格线不符合：%s" % (sum(bad_counts.values()), names), DETAIL_MAX_CHARS),
            ))
    if not visible and not unresolved:
        return CheckResult(not_applicable_note="表格没有可见的表格线，没有可检查的对象")
    notes = []
    if unresolved:
        notes.append(_unresolved_note(unresolved, "个单元格的"))
    if undetermined:
        notes.append("有 %d 处表格线的颜色或粗细解析不出来（主题色、没写粗细）" % undetermined)
    return CheckResult(
        violations=tuple(violations), actual_summary="可见表格线 %d 处，不符合 %d 处" % (visible, sum(bad_totals)),
        notes=tuple(notes), undetermined=undetermined, undetermined_what="处表格线",
    )


def check_table_border_color(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """表格线颜色为黑色 / 自动：每一条可见的表格线（含表格样式、条件格式带来的）颜色都应是黑色或自动色。"""
    if expected is not True:
        return CheckResult(unsupported="开关要求的机器值应为开关（是 / 否），暂不支持这种要求写法")

    def judge(border: Border) -> tuple[bool, Optional[dict], Optional[str], bool]:
        kind, rgb = border_color(border)
        if kind == "unknown":
            return False, None, None, True
        if kind in ("auto", "black"):
            return False, None, None, False
        return True, {"color": rgb, "kind": kind}, color_label("rgb", rgb), False

    return _with_requirement(_border_scan(document, judge), "表格线须为黑色或自动色")


def _with_requirement(result: CheckResult, requirement: str) -> CheckResult:
    violations = tuple(
        Violation(**{**violation.__dict__, "detail": clip("要求%s；%s" % (requirement, violation.detail), DETAIL_MAX_CHARS)})
        for violation in result.violations
    )
    return CheckResult(
        violations=violations, actual_summary=result.actual_summary or "", notes=result.notes,
        undetermined=result.undetermined, undetermined_what=result.undetermined_what,
        unsupported=result.unsupported, not_applicable_note=result.not_applicable_note,
    )


def check_table_line_width(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """表格线粗细：每一条可见表格线的粗细（磅）应是要求的数值，或落在要求的区间内；要求 0 表示不检查。"""
    want = _number_requirement(expected)
    if want is None:
        return CheckResult(unsupported="表格线粗细要求的机器值应是磅数（或区间），暂不支持这种要求写法")
    if want["max"] == 0:
        return CheckResult(not_applicable_note="表格线粗细要求为 0（不检查），本项不检查")
    display_want = "表格线粗细为%s磅" % _number_display(want, "")

    def judge(border: Border) -> tuple[bool, Optional[dict], Optional[str], bool]:
        width = border.width_pt
        if width is None:
            return False, None, None, True
        if _within(want, width, 0.0625):  # 八分之一磅是 Word 能存的最小单位
            return False, None, None, False
        return True, {"width_pt": width}, "%s磅" % fmt_number(width), False

    return _with_requirement(_border_scan(document, judge), display_want)


_BORDER_STYLE_NAMES = {
    "single": "单实线", "double": "双线", "dotted": "点线", "dashed": "虚线", "dotDash": "点划线", "dotDotDash": "双点划线",
    "triple": "三线", "thinThickSmallGap": "细粗双线（小间距）", "thickThinSmallGap": "粗细双线（小间距）",
    "thinThickThinSmallGap": "细粗细三线（小间距）", "thinThickMediumGap": "细粗双线", "thickThinMediumGap": "粗细双线",
    "thinThickThinMediumGap": "细粗细三线", "thinThickLargeGap": "细粗双线（大间距）", "thickThinLargeGap": "粗细双线（大间距）",
    "thinThickThinLargeGap": "细粗细三线（大间距）", "wave": "波浪线", "doubleWave": "双波浪线", "dashSmallGap": "短划虚线",
    "dashDotStroked": "划点线", "threeDEmboss": "立体浮雕线", "threeDEngrave": "立体雕刻线", "outset": "外凸线", "inset": "内凹线",
}


def check_table_border_style(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """表格线须为单实线：每一条可见表格线的线型都应是单实线（``single``）。"""
    if expected is not True:
        return CheckResult(unsupported="开关要求的机器值应为开关（是 / 否），暂不支持这种要求写法")

    def judge(border: Border) -> tuple[bool, Optional[dict], Optional[str], bool]:
        style = border.val or ""
        if style == "single":
            return False, None, None, False
        return True, {"style": style}, _BORDER_STYLE_NAMES.get(style, "其他线型（%s）" % style), False

    return _with_requirement(_border_scan(document, judge), "表格线为单实线")


# ---------------------------------------------------------------------------
# 表格文字环绕 / 整行空白
# ---------------------------------------------------------------------------


def check_table_no_wrap(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """表格不允许文字环绕：没有浮动表（``w:tblpPr``，文字绕着表格排）才合规；一张表一条违规记录。"""
    if expected is not True:
        return CheckResult(unsupported="开关要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    violations: list[Violation] = []
    total = 0
    for table in main_tables(document):
        total += 1
        if not table.is_floating:
            continue
        floating = table.floating
        paragraph = document.paragraphs[table.first_paragraph - 1] if table.first_paragraph else None
        violations.append(Violation(
            paragraph_index=paragraph.index if paragraph is not None else None,
            story=MAIN_STORY, section_index=paragraph.section_index if paragraph is not None else None,
            location_label=table_name(table),
            excerpt=clip(" ".join(paragraph.visible_text.split()), 500) if paragraph is not None else "",
            actual_value={"floating": True, "horizontal_anchor": floating.horizontal_anchor, "vertical_anchor": floating.vertical_anchor},
            actual_display="浮动表格（文字环绕）",
            detail=clip("表格不允许文字环绕；本表是浮动表格（%s）" % table_name(table), DETAIL_MAX_CHARS),
        ))
    if not total:
        return CheckResult(not_applicable_note="文档里没有表格，没有可检查的对象")
    return CheckResult(
        violations=tuple(violations), actual_summary="表格 %d 张，其中浮动表格 %d 张" % (total, len(violations)),
    )


def _cell_has_content(cell: TableCell) -> bool:
    """格里有看得见的东西：文字、行内图形，或嵌套表格里有内容。"""
    for paragraph in cell.paragraphs:
        if paragraph.visible_text.strip() or paragraph.object_indexes:
            return True
    return any(_cell_has_content(inner) for nested in cell.nested_tables for inner in _cells(nested))


def _row_is_blank(row: Any) -> bool:
    return bool(row.cells) and all(not _cell_has_content(cell) for cell in row.cells)


def check_no_empty_table_row(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许表格出现整行空白：某一行所有单元格既无文字、又无图片 / 图形 / 对象即为一条空行。

    只判「整行全空」；含纵向合并延续格的行跟着合并格走，不报；隐藏行不报。一行一条违规记录。
    """
    if expected is not True:
        return CheckResult(unsupported="开关要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    violations: list[Violation] = []
    rows_total = 0
    for table in main_tables(document):
        for row in table.rows:
            if row.hidden:
                continue
            rows_total += 1
            if any(cell.v_merge == "continue" for cell in row.cells) or not _row_is_blank(row):
                continue
            label = "%s 第 %d 行" % (table_name(table), row.index + 1)
            violations.append(Violation(
                paragraph_index=None, story=MAIN_STORY, location_label=label, actual_value={"empty_row": row.index + 1},
                actual_display="整行空白",
                detail=clip("不允许表格整行空白；%s的所有单元格都没有文字、图片或对象" % label, DETAIL_MAX_CHARS),
            ))
    if not rows_total:
        return CheckResult(not_applicable_note="表格里没有可检查的行，没有可检查的对象")
    return CheckResult(violations=tuple(violations), actual_summary="表格行 %d 行，其中整行空白 %d 行" % (rows_total, len(violations)))


# ---------------------------------------------------------------------------
# 参数型检测项（自身不产生违规）与表格截图
# ---------------------------------------------------------------------------


def _parameter_note(what: str, requested: str, applied: str) -> str:
    return (
        "%s：本项是辅助参数，自身不产生违规。方案里填的是「%s」；引擎目前按目录默认值（%s）生效，"
        "检查函数已留好同名参数，待任务调度把方案里的取值传进来后按方案值生效" % (what, requested, applied)
    )


def check_min_text_len(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """图表内最短检查字数：图表字体 / 字号、表内统一、对齐等检查跳过文字少于此数的单元格与文本框。"""
    want = _number_requirement(expected)
    if want is None:
        return CheckResult(unsupported="最短检查字数要求的机器值应是非负数（字），暂不支持这种要求写法")
    if want["min"] != want["max"]:
        return CheckResult(unsupported="最短检查字数应是一个数，暂不支持区间写法")
    return CheckResult(not_applicable_note=_parameter_note(
        "图表内最短检查字数", "%s 字" % fmt_number(want["min"]), "%d 字" % DEFAULT_MIN_TEXT_LEN))


def check_legacy_skip_font_size(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """图表字号不作要求（旧口径）：开启后图表内文字不做字体、字号要求。本项自身不产生违规。"""
    if expected is not True:
        return CheckResult(unsupported="开关要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    return CheckResult(not_applicable_note=(
        "旧口径开关已开启：图表内文字不做字体、字号要求。本项自身不产生违规；引擎目前不会因此跳过「图表字体」「图表字号」，"
        "请在方案里把这两项停用"
    ))


def check_textbox_as_figure(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """文本框内文字按图表检查：为真时「图表字体」「图表字号」的范围含文本框内文字。本项自身不产生违规。"""
    if expected is not True:
        return CheckResult(unsupported="开关要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    applied = "文本框内文字默认纳入图表范围" if DEFAULT_TEXTBOX_AS_FIGURE else "文本框内文字默认不纳入图表范围"
    return CheckResult(not_applicable_note=_parameter_note("文本框内文字按图表检查", "纳入图表范围", applied))


#: 图片名称 / 替代文字里像表格的字样
_TABLE_HINT = re.compile(r"表|table|截图|screenshot|sheet|excel|grid", re.IGNORECASE)
#: 像表格截图的形状：宽度不小于 8 厘米、宽高比在 1.5–14 之间（细长或近方的整块图）
_SCREENSHOT_MIN_WIDTH_EMU = 8 * 360000
_SCREENSHOT_RATIO = (1.5, 14.0)
_PICTURE_KINDS = ("inline_picture", "anchored_picture", "ole_object", "picture_placeholder")


def _picture_suspects(obj: Any) -> list[str]:
    """这张图片像表格截图的依据；没有就返回空表（仍算判不准）。"""
    reasons: list[str] = []
    text = " ".join(part for part in (obj.name, obj.descr) if part)
    if text and _TABLE_HINT.search(text):
        reasons.append("名称或替代文字含「%s」" % _TABLE_HINT.search(text).group(0))
    if obj.prog_id and "excel" in obj.prog_id.lower():
        reasons.append("是嵌入的 Excel 工作表对象（%s）" % obj.prog_id)
    if obj.width_emu and obj.height_emu and obj.kind in ("inline_picture", "anchored_picture"):
        ratio = obj.width_emu / obj.height_emu
        if obj.width_emu >= _SCREENSHOT_MIN_WIDTH_EMU and _SCREENSHOT_RATIO[0] <= ratio <= _SCREENSHOT_RATIO[1]:
            reasons.append("宽 %.1f 厘米、宽高比 %.1f，像整块表格截图" % (obj.width_emu / 360000, ratio))
    return reasons


def check_table_as_image(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """表格不得以图片格式插入：文档里的图片没法从文件本身看出是不是表格截图，只能给疑似依据。

    有图片就落「需人工确认」：名称 / 替代文字像表格、嵌入的 Excel 对象、形状像整块表格截图的先列出来，
    其余图片也要人工看；文档里没有图片才是「不适用」。
    """
    if expected is not True:
        return CheckResult(unsupported="开关要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    pictures = tuple(obj for obj in document.objects if obj.story == MAIN and obj.kind in _PICTURE_KINDS)
    if not pictures:
        return CheckResult(not_applicable_note="文档里没有图片，没有以图片格式插入的表格")
    suspects: list[str] = []
    for obj in pictures:
        reasons = _picture_suspects(obj)
        if not reasons:
            continue
        where = "第 %d 段" % obj.paragraph_index if obj.paragraph_index is not None else "正文"
        name = "「%s」" % obj.name if obj.name else ""
        suspects.append("%s的图片%s：%s" % (where, name, "；".join(reasons)))
    notes = []
    if suspects:
        notes.append("疑似表格截图 %d 处（%s）" % (len(suspects), "；".join(suspects[:6])))
    notes.append("文档里共 %d 张图片，无法从文件判断是不是表格截图，请逐张人工确认" % len(pictures))
    return CheckResult(
        undetermined=len(pictures), undetermined_what="张图片", notes=tuple(notes),
        actual_summary="图片 %d 张，其中疑似表格截图 %d 张" % (len(pictures), len(suspects)),
    )


__all__ = [
    "DEFAULT_MIN_TEXT_LEN", "DEFAULT_TEXTBOX_AS_FIGURE", "cell_edges", "cell_name", "check_cell_valign",
    "check_figure_font", "check_figure_size", "check_legacy_skip_font_size", "check_min_text_len",
    "check_no_cell_color", "check_no_empty_table_row", "check_table_as_image", "check_table_border_color",
    "check_table_border_style", "check_table_font_uniform", "check_table_first_indent", "check_table_line_spacing",
    "check_table_line_width", "check_table_no_wrap", "check_table_size_uniform", "check_table_text_align",
    "check_textbox_as_figure", "figure_units", "main_tables", "table_name", "unparsed_conditionals",
]
