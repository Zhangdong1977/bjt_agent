"""节的页面设置（w:sectPr）：纸张、方向、页边距、页码、文档网格、分节类型。

节与正文段落范围的对应、页眉页脚引用的解析与「沿用前一节」规则在 loader.py 里；这里只把一个
``w:sectPr`` 元素读成数据。长度单位都是 twip（换算成厘米用 Section 的 ``*_cm`` 属性）。
"""

from __future__ import annotations

from typing import Any, Optional

from backend.services.blind_check_docx.model import DocGrid, Section
from backend.services.blind_check_docx.xmlutil import W_VAL, on_off, to_int, w

#: 常见纸张的尺寸（宽、高，twip，按纵向）。顺序即匹配优先级——先按原方向比、再按转置比。
PAPER_SIZES: tuple[tuple[str, int, int], ...] = (
    ("A3", 16838, 23811),
    ("A4", 11906, 16838),
    ("A5", 8391, 11906),
    ("A6", 4764, 6717),
    ("B4", 14173, 20046),
    ("B5", 9978, 14173),
    ("Letter", 12240, 15840),
    ("Legal", 12240, 20160),
    ("Tabloid", 15840, 24480),
    ("Folio", 11906, 18706),
)

#: 认纸张时允许的误差（twip；20 缇 ≈ 0.35 毫米，容得下不同软件写出的取整差）
PAPER_TOLERANCE_TWIPS = 20


def detect_paper(width: Optional[int], height: Optional[int], tolerance: int = PAPER_TOLERANCE_TWIPS) -> Optional[str]:
    """按宽高认纸张：A4 / A3 / A5 / Letter …；横向的也认得（宽高转置再比一次）；认不出返回 None。"""
    if width is None or height is None:
        return None
    for name, paper_width, paper_height in PAPER_SIZES:
        if abs(width - paper_width) <= tolerance and abs(height - paper_height) <= tolerance:
            return name
    for name, paper_width, paper_height in PAPER_SIZES:
        if abs(width - paper_height) <= tolerance and abs(height - paper_width) <= tolerance:
            return name
    return None


def _attr(element: Any, name: str) -> Optional[str]:
    """子元素 ``w:<name>`` 的 w:val（如 w:type、w:vAlign）。"""
    child = element.find(w(name)) if element is not None else None
    value = child.get(W_VAL) if child is not None else None
    return value.strip() or None if value is not None else None


def _own_attr(element: Any, name: str) -> Optional[str]:
    """元素自己的某个属性（如 w:docGrid/@w:type）。"""
    value = element.get(w(name)) if element is not None else None
    return value.strip() or None if value is not None else None


def _own_int_attr(element: Any, name: str) -> Optional[int]:
    return to_int(element.get(w(name))) if element is not None and element.get(w(name)) is not None else None


def parse_section(sect_pr: Any, index: int) -> Section:
    """一个 w:sectPr 元素 → Section（页眉页脚引用由 loader 填）。sect_pr 为 None 给全缺省的一节。"""
    if sect_pr is None:
        return Section(index=index)
    pg_sz = sect_pr.find(w("pgSz"))
    pg_mar = sect_pr.find(w("pgMar"))
    width = to_int(pg_sz.get(w("w"))) if pg_sz is not None else None
    height = to_int(pg_sz.get(w("h"))) if pg_sz is not None else None
    raw_orient = (pg_sz.get(w("orient")).strip() if pg_sz is not None and pg_sz.get(w("orient")) else "")
    orientation = raw_orient or ("landscape" if width is not None and height is not None and width > height else "portrait")
    grid = sect_pr.find(w("docGrid"))
    cols = sect_pr.find(w("cols"))
    return Section(
        index=index,
        page_width=width,
        page_height=height,
        orientation=orientation,
        paper=detect_paper(width, height),
        margin_top=to_int(pg_mar.get(w("top"))) if pg_mar is not None else None,
        margin_right=to_int(pg_mar.get(w("right"))) if pg_mar is not None else None,
        margin_bottom=to_int(pg_mar.get(w("bottom"))) if pg_mar is not None else None,
        margin_left=to_int(pg_mar.get(w("left"))) if pg_mar is not None else None,
        margin_header=to_int(pg_mar.get(w("header"))) if pg_mar is not None else None,
        margin_footer=to_int(pg_mar.get(w("footer"))) if pg_mar is not None else None,
        margin_gutter=to_int(pg_mar.get(w("gutter"))) if pg_mar is not None else None,
        title_pg=on_off(sect_pr.find(w("titlePg"))) is True,
        break_type=_attr(sect_pr, "type"),
        page_number_format=_attr_of(sect_pr, "pgNumType", "fmt"),
        page_number_start=_attr_of_int(sect_pr, "pgNumType", "start"),
        doc_grid=DocGrid(
            type=_own_attr(grid, "type"),  # w:docGrid 的取值都在它自己的属性上
            line_pitch=_own_int_attr(grid, "linePitch"),
            char_space=_own_int_attr(grid, "charSpace"),
        ) if grid is not None else None,
        columns=to_int(cols.get(w("num"))) if cols is not None and cols.get(w("num")) is not None else None,
        column_space=to_int(cols.get(w("space"))) if cols is not None else None,
        vertical_align=_attr(sect_pr, "vAlign"),
        text_direction=_attr(sect_pr, "textDirection"),
        bidi=on_off(sect_pr.find(w("bidi"))) if sect_pr.find(w("bidi")) is not None else None,
    )


def _attr_of(element: Any, child: str, attr: str) -> Optional[str]:
    node = element.find(w(child)) if element is not None else None
    value = node.get(w(attr)) if node is not None else None
    return value.strip() or None if value is not None else None


def _attr_of_int(element: Any, child: str, attr: str) -> Optional[int]:
    return to_int(_attr_of(element, child, attr))


__all__ = ["PAPER_SIZES", "PAPER_TOLERANCE_TWIPS", "detect_paper", "parse_section"]
