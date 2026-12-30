"""表格属性：w:tblPr / w:trPr / w:tcPr 的解析，以及表格样式条件格式的命中与合并。

条件格式命中规则（哪些 w:tblStylePr 对某个单元格生效）按 Word 的「样式选项」来：w:tblLook 的
firstRow / lastRow / firstColumn / lastColumn 四个开关，隔行 / 隔列底纹开关（noHBand / noVBand 为「不显示」），
加上四个角格。表格没写 w:tblLook 时用表格样式自带的那份；段落上的 w:cnfStyle 可以逐项覆盖。
多个条件同时命中时按 CONDITIONAL_ORDER 的顺序依次套用、后面的覆盖前面的——**枚举顺序即应用顺序**
这一条 ECMA-376 没有明说，是按 Word 的表现取的近似（见任务报告的「拿不准的决定」）。

表格样式自身与各条件格式里的 tcPr / tblPr 也并入有效值：
    表格边框：表格样式 tblPr → wholeTable 条件格式 → 表格直接格式；
    单元格：上面的表格边框 < 条件格式的 tcBorders < 单元格直接格式；底纹、垂直对齐同理。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping, Optional

from backend.services.blind_check_docx.model import (
    Border,
    CellBorders,
    Shading,
    TableBorders,
    TableFloating,
    TableLook,
    TableWidth,
)
from backend.services.blind_check_docx.styles import (
    CONDITIONAL_ORDER,
    StyleDef,
    parse_border_sides,
    parse_shading,
    parse_table_look,
)
from backend.services.blind_check_docx.xmlutil import (
    W_VAL,
    first_child,
    on_off,
    to_int,
    w,
)

#: 条件格式的名字与 w:tblLook / w:cnfStyle 里的属性名一致
_EDGE_FLAGS = ("firstRow", "lastRow", "firstCol", "lastCol")
_CORNERS = (("nwCell", "firstRow", "firstCol"), ("neCell", "firstRow", "lastCol"),
            ("swCell", "lastRow", "firstCol"), ("seCell", "lastRow", "lastCol"))
_TABLE_SIDES = ("top", "left", "bottom", "right", "insideH", "insideV")
_CELL_SIDES = _TABLE_SIDES + ("tl2br", "tr2bl")


@dataclass(frozen=True)
class TableProps:
    """表格的直接属性（不含表格样式）。"""

    style_id: Optional[str] = None
    width: Optional[TableWidth] = None
    alignment: Optional[str] = None  # w:jc：left / center / right
    layout: Optional[str] = None  # fixed / autofit
    borders: Mapping[str, Border] = field(default_factory=dict)
    shading: Optional[Shading] = None
    floating: Optional[TableFloating] = None
    indent: Optional[int] = None  # twip
    look: TableLook = TableLook()
    bidi_visual: Optional[bool] = None


@dataclass(frozen=True)
class RowProps:
    """行的直接属性。``height`` 单位 twip。"""

    height: Optional[int] = None
    height_rule: Optional[str] = None  # auto / atLeast / exact
    cant_split: Optional[bool] = None
    is_header: Optional[bool] = None
    hidden: Optional[bool] = None
    grid_before: Optional[int] = None
    grid_after: Optional[int] = None


@dataclass(frozen=True)
class CellProps:
    """单元格的直接属性（不含表格样式）。"""

    width: Optional[TableWidth] = None
    grid_span: int = 1
    v_merge: Optional[str] = None  # restart / continue
    h_merge: Optional[str] = None
    shading: Optional[Shading] = None
    borders: Mapping[str, Border] = field(default_factory=dict)
    v_align: Optional[str] = None  # top / center / bottom / both
    text_direction: Optional[str] = None
    no_wrap: Optional[bool] = None
    hide_mark: Optional[bool] = None
    cnf_flags: Optional[Mapping[str, bool]] = None  # w:tcPr/w:cnfStyle：对本格条件格式的逐项覆盖


def _val(parent: Any, child: str) -> Optional[str]:
    node = first_child(parent, w(child)) if parent is not None else None
    value = node.get(W_VAL) if node is not None else None
    return value.strip() or None if value is not None else None


def _table_width(parent: Any, child: str) -> Optional[TableWidth]:
    node = first_child(parent, w(child)) if parent is not None else None
    if node is None:
        return None
    raw = node.get(w("w")) or node.get(W_VAL)
    value = to_int(raw)
    return TableWidth(value=value, unit=node.get(w("type"))) if value is not None else None


def _cnf_flags(parent: Any) -> Optional[dict[str, bool]]:
    node = first_child(parent, w("cnfStyle")) if parent is not None else None
    if node is None:
        return None
    return {name.rsplit("}", 1)[-1]: on_off(node, name) for name in node.attrib}


def parse_table_props(tbl_pr: Any) -> TableProps:
    """w:tblPr → TableProps。"""
    if tbl_pr is None:
        return TableProps()
    tblp = first_child(tbl_pr, w("tblpPr"))
    floating = None
    if tblp is not None:
        floating = TableFloating(
            horizontal_anchor=tblp.get(w("horzAnchor")) or None,
            vertical_anchor=tblp.get(w("vertAnchor")) or None,
            left=to_int(tblp.get(w("leftFrom"))),
            top=to_int(tblp.get(w("topFrom"))),
            right=to_int(tblp.get(w("rightFrom"))),
            bottom=to_int(tblp.get(w("bottomFrom"))),
            x_spec=tblp.get(w("tblpXSpec")) or None,
            y_spec=tblp.get(w("tblpYSpec")) or None,
            overlap=_val(tbl_pr, "tblOverlap"),
        )
    indent_node = first_child(tbl_pr, w("tblInd"))
    bidi_node = first_child(tbl_pr, w("bidiVisual"))
    layout_node = first_child(tbl_pr, w("tblLayout"))  # w:tblLayout 的取值在 w:type（不是 w:val）
    layout = (layout_node.get(w("type")) or "").strip() or None if layout_node is not None else None
    return TableProps(
        style_id=_val(tbl_pr, "tblStyle"),
        width=_table_width(tbl_pr, "tblW"),
        alignment=_val(tbl_pr, "jc"),
        layout=layout,
        borders=parse_border_sides(first_child(tbl_pr, w("tblBorders")), _TABLE_SIDES),
        shading=parse_shading(first_child(tbl_pr, w("shd"))),
        floating=floating,
        indent=to_int(indent_node.get(w("w"))) if indent_node is not None else None,
        look=parse_table_look(first_child(tbl_pr, w("tblLook"))),
        bidi_visual=on_off(bidi_node) if bidi_node is not None else None,
    )


def parse_row_props(tr_pr: Any) -> RowProps:
    """w:trPr → RowProps。"""
    if tr_pr is None:
        return RowProps()
    height = first_child(tr_pr, w("trHeight"))
    cant_split = first_child(tr_pr, w("cantSplit"))
    header = first_child(tr_pr, w("tblHeader"))
    hidden = first_child(tr_pr, w("hidden"))
    return RowProps(
        height=to_int(height.get(W_VAL)) if height is not None else None,
        height_rule=(height.get(w("hRule")) or None) if height is not None else None,
        cant_split=on_off(cant_split) if cant_split is not None else None,
        is_header=on_off(header) if header is not None else None,
        hidden=on_off(hidden) if hidden is not None else None,
        grid_before=to_int(_val_raw(tr_pr, "gridBefore")),
        grid_after=to_int(_val_raw(tr_pr, "gridAfter")),
    )


def _val_raw(parent: Any, child: str) -> Optional[str]:
    node = first_child(parent, w(child)) if parent is not None else None
    return node.get(W_VAL) if node is not None else None


def parse_cell_props(tc_pr: Any) -> CellProps:
    """w:tcPr → CellProps。"""
    if tc_pr is None:
        return CellProps()
    span = to_int(_val_raw(tc_pr, "gridSpan"))
    v_merge_node = first_child(tc_pr, w("vMerge"))
    h_merge_node = first_child(tc_pr, w("hMerge"))
    no_wrap = first_child(tc_pr, w("noWrap"))
    hide_mark = first_child(tc_pr, w("hideMark"))
    return CellProps(
        width=_table_width(tc_pr, "tcW"),
        grid_span=span if span is not None and span > 0 else 1,
        v_merge=(_val(tc_pr, "vMerge") or "continue") if v_merge_node is not None else None,
        h_merge=(_val(tc_pr, "hMerge") or "continue") if h_merge_node is not None else None,
        shading=parse_shading(first_child(tc_pr, w("shd"))),
        borders=parse_border_sides(first_child(tc_pr, w("tcBorders")), _CELL_SIDES),
        v_align=_val(tc_pr, "vAlign"),
        text_direction=_val(tc_pr, "textDirection"),
        no_wrap=on_off(no_wrap) if no_wrap is not None else None,
        hide_mark=on_off(hide_mark) if hide_mark is not None else None,
        cnf_flags=_cnf_flags(tc_pr),
    )


def cell_conditionals(
    look: TableLook,
    row_index: int,
    row_count: int,
    col_start: int,
    col_end: int,
    col_count: int,
    overrides: Optional[Iterable[Mapping[str, bool]]] = None,
) -> tuple[str, ...]:
    """某个单元格 / 段落命中的条件格式，按应用顺序排好。

    ``col_start`` / ``col_end`` 是格子在网格里占的起止列（含两端）；``overrides`` 是 w:cnfStyle 的逐项覆盖
    （格上的、段上的，后面的优先）。
    """
    flags = {
        "firstRow": look.first_row and row_index == 0,
        "lastRow": look.last_row and row_index == row_count - 1,
        "firstCol": look.first_col and col_start == 0,
        "lastCol": look.last_col and col_end == col_count - 1,
        "band1Vert": not look.no_v_band and col_start % 2 == 1,
        "band2Vert": not look.no_v_band and col_start % 4 == 3,
        "band1Horz": not look.no_h_band and row_index % 2 == 1,
        "band2Horz": not look.no_h_band and row_index % 4 == 3,
    }
    for corner, row_flag, col_flag in _CORNERS:
        flags[corner] = flags[row_flag] and flags[col_flag]
    for override in overrides or ():
        for name, value in override.items():
            if name in flags:
                flags[name] = value
    return tuple(name for name in CONDITIONAL_ORDER if flags.get(name))


def _style_tcpr_layers(chain: tuple[StyleDef, ...], conditionals: Iterable[str]) -> list[Any]:
    """表格样式里要对单元格生效的 tcPr 元素，按应用顺序：样式自身的 → wholeTable 的 → 各命中条件的。"""
    layers: list[Any] = []
    for definition in chain:
        if definition.tcpr is not None:
            layers.append(definition.tcpr)
    wanted = ("wholeTable",) + tuple(conditionals)
    for conditional in wanted:
        for definition in chain:
            container = definition.conditional.get(conditional)
            if container is None:
                continue
            tcpr = first_child(container, w("tcPr"))
            if tcpr is not None:
                layers.append(tcpr)
    return layers


def style_table_borders(chain: tuple[StyleDef, ...], direct: Mapping[str, Border]) -> dict[str, Border]:
    """表格的有效边框：表格样式 tblPr → wholeTable 条件格式 → 表格直接格式（逐边覆盖）。"""
    borders: dict[str, Border] = {}
    for definition in chain:
        if definition.tblpr is not None:
            borders.update(parse_border_sides(first_child(definition.tblpr, w("tblBorders")), _TABLE_SIDES))
        whole = definition.conditional.get("wholeTable")
        if whole is not None:
            borders.update(parse_border_sides(first_child(first_child(whole, w("tblPr")), w("tblBorders")), _TABLE_SIDES))
    borders.update(direct)
    return borders


def style_table_shading(chain: tuple[StyleDef, ...], direct: Optional[Shading]) -> Optional[Shading]:
    """表格的有效底纹：表格样式 tblPr → wholeTable 条件格式 → 表格直接格式。"""
    shading = None
    for definition in chain:
        if definition.tblpr is not None:
            found = parse_shading(first_child(definition.tblpr, w("shd")))
            shading = found if found is not None else shading
        whole = definition.conditional.get("wholeTable")
        if whole is not None:
            found = parse_shading(first_child(first_child(whole, w("tblPr")), w("shd")))
            shading = found if found is not None else shading
    return direct if direct is not None else shading


def merge_cell_style(
    chain: tuple[StyleDef, ...],
    conditionals: Iterable[str],
    props: CellProps,
    table_borders: Mapping[str, Border],
) -> CellProps:
    """把表格样式（条件格式）并进单元格属性：``shading`` / ``v_align`` / ``borders`` 换成有效值。"""
    shading = props.shading
    v_align = props.v_align
    borders = dict(table_borders)
    for tcpr in _style_tcpr_layers(chain, conditionals):
        shd = first_child(tcpr, w("shd"))
        if shd is not None:
            shading = parse_shading(shd)
        valign = first_child(tcpr, w("vAlign"))
        if valign is not None and (valign.get(W_VAL) or "").strip():
            v_align = valign.get(W_VAL).strip()
        borders.update(parse_border_sides(first_child(tcpr, w("tcBorders")), _CELL_SIDES))
    if props.shading is not None:
        shading = props.shading
    if props.v_align is not None:
        v_align = props.v_align
    borders.update(props.borders)
    return replace(props, shading=shading, v_align=v_align, borders=borders)


def borders_to_table(borders: Mapping[str, Border]) -> TableBorders:
    """逐边字典 → TableBorders。"""
    return TableBorders(
        top=borders.get("top"), left=borders.get("left"), bottom=borders.get("bottom"), right=borders.get("right"),
        inside_h=borders.get("insideH"), inside_v=borders.get("insideV"),
    )


def borders_to_cell(borders: Mapping[str, Border]) -> CellBorders:
    """逐边字典 → CellBorders。"""
    return CellBorders(
        top=borders.get("top"), left=borders.get("left"), bottom=borders.get("bottom"), right=borders.get("right"),
        inside_h=borders.get("insideH"), inside_v=borders.get("insideV"),
        tl2br=borders.get("tl2br"), tr2bl=borders.get("tr2bl"),
    )


__all__ = [
    "CellProps",
    "RowProps",
    "TableProps",
    "borders_to_cell",
    "borders_to_table",
    "cell_conditionals",
    "merge_cell_style",
    "parse_cell_props",
    "parse_row_props",
    "parse_table_props",
    "style_table_borders",
    "style_table_shading",
]
