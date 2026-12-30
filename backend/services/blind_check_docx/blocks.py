"""正文与表格的遍历：块级元素 → 段落 / 表格 / 文本框，表格单元格 → 段落。

``BlockWalker`` 是装载器的一半（loader.Loader 继承它），用到装载器上的这些成员：
``formats``（有效格式解析器）；``paragraphs`` / ``tables`` / ``revisions`` / ``comment_anchors``
（装载结果）；``count()`` / ``note_unknown()``（记 warnings）；``add_objects()`` / ``build_textbox()``
（图形对象与文本框）；``_settings`` / ``_section_breaks``。

遍历顺序就是文档顺序，所以正文段序号与 Word 的正文故事一致：w:p 计数，表格按行、按格下钻，
内容控件（w:sdt）与修订容器（w:ins / w:del …）原样下钻。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Optional

from backend.services.blind_check_docx.drawings import choose_alternate_content
from backend.services.blind_check_docx.model import (
    MAIN,
    CommentAnchor,
    Paragraph,
    Revision,
    Table,
    TableCell,
    TableRow,
)
from backend.services.blind_check_docx.paragraphs import ParagraphBuilder
from backend.services.blind_check_docx.styles import FormatResolver, parse_ppr, parse_table_look, table_style_key
from backend.services.blind_check_docx.tables import (
    borders_to_cell,
    borders_to_table,
    cell_conditionals,
    merge_cell_style,
    parse_cell_props,
    parse_row_props,
    parse_table_props,
    style_table_borders,
    style_table_shading,
)
from backend.services.blind_check_docx.xmlutil import (
    MC_ALTERNATE_CONTENT,
    M_OMATH,
    M_OMATHPARA,
    W_AUTHOR,
    W_CELLDEL,
    W_CELLINS,
    W_CELLMERGE,
    W_COMMENTRANGEEND,
    W_COMMENTRANGESTART,
    W_DATE,
    W_DEL,
    W_ID,
    W_INS,
    W_MOVEFROM,
    W_MOVETO,
    W_P,
    W_PPR,
    W_SECTPR,
    W_SECTPRCHANGE,
    W_TBL,
    W_TBLGRID,
    W_TBLGRIDCHANGE,
    W_TBLPR,
    W_TBLPRCHANGE,
    W_TBLPREXCHANGE,
    W_TC,
    W_TCPR,
    W_TCPRCHANGE,
    W_TR,
    W_TRPR,
    W_TRPRCHANGE,
    first_child,
    to_int,
    w,
)

#: 修订容器：标签 → 修订种类
REVISION_KINDS = {W_INS: "ins", W_DEL: "del", W_MOVEFROM: "moveFrom", W_MOVETO: "moveTo"}
#: 包着块级内容的容器：下钻到指定子元素（None = 元素本身）
_BLOCK_WRAPPERS = {w("sdt"): w("sdtContent"), w("sdtContent"): None, w("customXml"): None, w("smartTag"): None}
#: 块级可以直接跳过的元素（书签、校对标记、节属性，以及单元格 / 表格自己的属性元素——它们不是内容）
_BLOCK_SKIP = frozenset(
    {W_SECTPR, W_SECTPRCHANGE, w("bookmarkStart"), w("bookmarkEnd"), w("proofErr"), w("permStart"),
     w("permEnd"), w("tcPr"), w("tblPr"), w("tblPrEx"), w("tblGrid")}
)
_WRAPPER_TAGS = frozenset(_BLOCK_WRAPPERS) | frozenset(REVISION_KINDS)


@dataclass
class StoryState:
    """装载期的一个故事（正文 / 页眉页脚 / 文本框 / 脚注尾注 / 批注）。"""

    name: str
    part: Optional[str]  # 所在部件名；正文为 None
    rels: Any  # 所在部件的关系（超链接、图片要用）
    paragraphs: list[Paragraph]
    textbox_id: Optional[int] = None  # 文本框内段落：所在文本框序号
    section_index: int = 0  # 仅正文：本段之前已经结束的节数
    pending_comment_starts: list[int] = field(default_factory=list)  # 段落之间的批注范围起点


def _inner_of(element: Any) -> Any:
    """容器元素里真正装内容的那一层。"""
    target = _BLOCK_WRAPPERS.get(element.tag)
    return first_child(element, target) if target is not None else element


def _wrapper_revision(element: Any) -> Optional[tuple[str, Optional[str], Optional[str], Optional[str]]]:
    kind = REVISION_KINDS.get(element.tag)
    return (kind, element.get(W_AUTHOR), element.get(W_DATE), element.get(W_ID)) if kind else None


def rows_of(tbl: Any) -> list[tuple[Any, Optional[tuple]]]:
    """表格的行：``[(w:tr, 行级修订) ]``，含包在内容控件 / 修订容器里的行。"""
    rows: list[tuple[Any, Optional[tuple]]] = []
    for child in tbl:
        if child.tag == W_TR:
            rows.append((child, None))
        elif child.tag in _WRAPPER_TAGS:
            revision = _wrapper_revision(child)
            inner = _inner_of(child)
            if inner is None:
                continue
            for tr in inner:
                if tr.tag == W_TR:
                    rows.append((tr, revision))
    return rows


def cells_of(tr: Any) -> list[Any]:
    """行的单元格，含包在内容控件里的。"""
    cells: list[Any] = []
    for child in tr:
        if child.tag == W_TC:
            cells.append(child)
        elif child.tag in _BLOCK_WRAPPERS:
            inner = _inner_of(child)
            if inner is not None:
                cells.extend(tc for tc in inner if tc.tag == W_TC)
    return cells


def _grid_span(tc: Any) -> int:
    span_node = first_child(first_child(tc, W_TCPR), w("gridSpan"))
    span = to_int(span_node.get(w("val"))) if span_node is not None else None
    return span if span is not None and span > 0 else 1


def row_width(rows: list[tuple[Any, Optional[tuple]]]) -> int:
    """没有 w:tblGrid 时，按各行 gridSpan 之和估算网格列数。"""
    widest = 0
    for tr, _revision in rows:
        widest = max(widest, sum(_grid_span(tc) for tc in cells_of(tr)))
    return widest


class BlockWalker:
    """块级遍历（由 loader.Loader 继承）。"""

    formats: FormatResolver
    revisions: list[Revision]
    comment_anchors: dict[int, list[CommentAnchor]]

    # -- 块级 -------------------------------------------------------------------------------

    def _walk_blocks(
        self,
        container: Any,
        *,
        story: StoryState,
        table: Optional[Table],
        cell: Optional[TableCell],
        block_revision: Optional[tuple],
    ) -> None:
        for el in container:
            tag = el.tag
            if tag == W_P:
                self._add_paragraph(el, story, table, cell, block_revision)  # type: ignore[attr-defined]
            elif tag == W_TBL:
                self._walk_table(el, story, parent_table=table, cell=cell, block_revision=block_revision)
            elif tag in _BLOCK_WRAPPERS:
                inner = _inner_of(el)
                if inner is not None:
                    self._walk_blocks(inner, story=story, table=table, cell=cell, block_revision=block_revision)
            elif tag in REVISION_KINDS:
                self._walk_blocks(
                    el, story=story, table=table, cell=cell, block_revision=_wrapper_revision(el))
            elif tag == MC_ALTERNATE_CONTENT:
                branch = choose_alternate_content(el)
                if branch is not None:
                    self._walk_blocks(branch, story=story, table=table, cell=cell, block_revision=block_revision)
            elif tag == W_COMMENTRANGESTART:
                comment_id = to_int(el.get(W_ID))
                if comment_id is not None:
                    story.pending_comment_starts.append(comment_id)
            elif tag == W_COMMENTRANGEEND:
                comment_id = to_int(el.get(W_ID))
                if comment_id is not None:
                    self._comment_end_between_paragraphs(story, comment_id)
            elif tag in _BLOCK_SKIP:
                continue
            elif tag == w("altChunk"):
                self.count("altChunk")  # type: ignore[attr-defined]
            elif tag == M_OMATHPARA or tag == M_OMATH:
                # 独占一段的公式（块级 m:oMathPara / m:oMath）：Word 里它也是一个段落，照常计数
                self._add_paragraph(el if tag == M_OMATHPARA else [el], story, table, cell, block_revision)  # type: ignore[arg-defined]
            else:
                # 不认识的块级元素：记一笔并下钻，里面的段落照常读出来
                self.note_unknown(tag)  # type: ignore[attr-defined]
                if len(el):
                    self._walk_blocks(el, story=story, table=table, cell=cell, block_revision=block_revision)

    def _comment_end_between_paragraphs(self, story: StoryState, comment_id: int) -> None:
        """段落之间的 commentRangeEnd：批注范围的终点落在上一段的末尾。"""
        if not story.paragraphs:
            return
        previous = story.paragraphs[-1]
        updated = replace(previous, comment_ids=tuple(sorted(set(previous.comment_ids) | {comment_id})))
        story.paragraphs[-1] = updated
        if previous.cell is not None:
            previous.cell.paragraphs = tuple(updated if p is previous else p for p in previous.cell.paragraphs)
        self.comment_anchors.setdefault(comment_id, []).append(
            CommentAnchor(
                comment_id=comment_id, story=story.name, part=story.part, paragraph_index=previous.index,
                char_start=None, char_end=len(previous.text),
            )
        )

    # -- 段落 -------------------------------------------------------------------------------

    def _add_paragraph(
        self,
        el: Any,
        story: StoryState,
        table: Optional[Table],
        cell: Optional[TableCell],
        block_revision: Optional[tuple],
    ) -> Paragraph:
        index = len(story.paragraphs) + 1 if story.name == MAIN else None
        ppr = first_child(el, W_PPR)
        direct = parse_ppr(ppr, self.formats.unknown)
        table_key = self._table_key_for(cell, direct.pop("cnf_style", None))
        context = self.formats.paragraph_context(ppr, direct, table_key)
        mark_props = self.formats.mark_format(context, ppr)
        ends_section = False
        sect_pr = first_child(ppr, W_SECTPR) if ppr is not None else None
        if sect_pr is not None:
            if story.name == MAIN:
                ends_section = True
                self._section_breaks.append((index, sect_pr))  # type: ignore[attr-defined]
            else:
                self.count("sect_pr_outside_main")  # type: ignore[attr-defined]
        builder = ParagraphBuilder(self, story, index, context, block_revision)  # type: ignore[arg-type]
        for comment_id in story.pending_comment_starts:  # 上一段之后开始的批注范围：从本段开头算
            builder.comment_mark(comment_id)["start"] = 0
            builder.comment_ids.add(comment_id)
        story.pending_comment_starts.clear()
        paragraph = builder.build(
            el, ppr=ppr, ordinal=len(story.paragraphs) + 1, mark_props=mark_props, ends_section=ends_section,
            section_index=story.section_index if story.name == MAIN else None, table=table, cell=cell,
        )
        story.paragraphs.append(paragraph)
        if table is not None and story.name == MAIN:
            if table.first_paragraph is None:
                table.first_paragraph = index
            table.last_paragraph = index
        if ends_section:
            story.section_index += 1
        return paragraph

    def _table_key_for(self, cell: Optional[TableCell], cnf_override: Any) -> Optional[tuple]:
        """段落所在格的表格样式上下文；段落自己带了 w:cnfStyle 时按它重算命中的条件格式
        （格上的 w:cnfStyle 已经算进 ``cell.conditionals``）。"""
        if cell is None or cell.table is None:
            return None
        if not cnf_override:
            return table_style_key(cell.table.style_id, cell.conditionals)
        table = cell.table
        overrides = [cell.cnf_flags] if cell.cnf_flags else []
        overrides.append(dict(cnf_override))
        conditionals = cell_conditionals(
            table.look, cell.row_index, len(table.rows), cell.grid_col_start,
            cell.grid_col_start + cell.grid_span - 1, table.column_count, overrides,
        )
        return table_style_key(table.style_id, conditionals)

    # -- 表格 -------------------------------------------------------------------------------

    def _walk_table(
        self,
        tbl: Any,
        story: StoryState,
        *,
        parent_table: Optional[Table],
        cell: Optional[TableCell],
        block_revision: Optional[tuple],
    ) -> Table:
        table = Table(
            index=len(self.tables) + 1, story=story.name, part=story.part,  # type: ignore[attr-defined]
            parent_table_index=parent_table.index if parent_table is not None else None,
        )
        self.tables.append(table)  # type: ignore[attr-defined]
        if cell is not None:
            cell.nested_tables = cell.nested_tables + (table,)
        tbl_pr = first_child(tbl, W_TBLPR)
        props = parse_table_props(tbl_pr)
        style_id = props.style_id or self._settings.default_table_style or self.formats.styles.default_table_id  # type: ignore[attr-defined]
        chain = self.formats.styles.chain(style_id) if style_id else ()
        look_element = first_child(tbl_pr, w("tblLook")) if tbl_pr is not None else None
        # 表格没写 w:tblLook 时用表格样式自带的那份
        look = parse_table_look(look_element) if look_element is not None else (
            chain[-1].table_look if chain else None) or parse_table_look(None)
        grid = first_child(tbl, W_TBLGRID)
        table.grid_widths = tuple(
            to_int(col.get(w("w"))) for col in grid if col.tag == w("gridCol")) if grid is not None else ()
        row_elements = rows_of(tbl)
        row_count = len(row_elements)
        col_count = len(table.grid_widths) or row_width(row_elements)
        table.rows = tuple(TableRow(index=i, table=table) for i in range(row_count))
        table_borders = style_table_borders(chain, props.borders)
        # 表格的样式号、样式选项、边框等要先挂上：下面走单元格里的段落时，表格样式那一层要靠它们
        table.style_id = style_id
        table.width, table.alignment, table.layout = props.width, props.alignment, props.layout
        table.borders = borders_to_table(
            {side: self.formats.finish_border(border) for side, border in table_borders.items()}
        ) if table_borders else None
        table.shading = self.formats.finish_shading(style_table_shading(chain, props.shading))
        table.floating, table.indent, table.look = props.floating, props.indent, look
        table.bidi_visual = props.bidi_visual

        for row_index, (tr, row_revision) in enumerate(row_elements):
            row = table.rows[row_index]
            tr_pr = first_child(tr, W_TRPR)
            row_props = parse_row_props(tr_pr)
            row.height, row.height_rule = row_props.height, row_props.height_rule
            row.cant_split, row.is_header, row.hidden = row_props.cant_split, row_props.is_header, row_props.hidden
            col = 0
            cells: list[TableCell] = []
            paragraph_start = len(story.paragraphs)
            for cell_index, tc in enumerate(cells_of(tr)):
                tc_pr = first_child(tc, W_TCPR)
                cell_props = parse_cell_props(tc_pr)
                span = cell_props.grid_span
                cell_obj = TableCell(
                    index=cell_index, row_index=row_index, grid_col_start=col, grid_span=span,
                    v_merge=cell_props.v_merge, h_merge=cell_props.h_merge, width=cell_props.width,
                    text_direction=cell_props.text_direction, no_wrap=cell_props.no_wrap,
                    hide_mark=cell_props.hide_mark, cnf_flags=cell_props.cnf_flags, table=table,
                    # 格自己带了 w:cnfStyle 时按它逐项覆盖（否则格上的底纹会套到已被关掉的条件格式上）
                    conditionals=cell_conditionals(
                        look, row_index, row_count, col, col + span - 1, col_count,
                        [cell_props.cnf_flags] if cell_props.cnf_flags else None),
                )
                merged = merge_cell_style(chain, cell_obj.conditionals, cell_props, table_borders)
                cell_obj.shading = self.formats.finish_shading(merged.shading)
                cell_obj.borders = borders_to_cell(
                    {side: self.formats.finish_border(border) for side, border in merged.borders.items()}
                ) if merged.borders else None
                cell_obj.v_align = merged.v_align
                self._walk_blocks(tc, story=story, table=table, cell=cell_obj, block_revision=block_revision)
                # 只要直接放在本格里的段落；嵌套表格里的段落算在里层表格的格上（见 nested_tables）
                cell_obj.paragraphs = tuple(
                    p for p in story.paragraphs[paragraph_start:] if p.cell is cell_obj)
                paragraph_start = len(story.paragraphs)
                if cell_props.v_merge:
                    cell_obj.merge_origin = _merge_origin(table.rows, row_index, col)
                cell_obj.revisions = self._cell_revisions(tc_pr, story, cell_obj)
                self.revisions.extend(cell_obj.revisions)
                cells.append(cell_obj)
                col += span
            row.cells = tuple(cells)
            row.revisions = self._row_revisions(tr, tr_pr, story, row, row_revision)
            self.revisions.extend(row.revisions)

        table.revisions = self._table_revisions(tbl, tbl_pr, story, table)
        self.revisions.extend(table.revisions)
        return table

    def _first_index(self, paragraphs: Any) -> Optional[int]:
        return next((p.index for p in paragraphs if p.index is not None), None)

    def _revision(self, kind: str, where: str, element: Any, story: StoryState, paragraph_index: Optional[int]) -> Revision:
        return Revision(
            kind=kind, where=where, story=story.name, part=story.part, paragraph_index=paragraph_index,
            author=element.get(W_AUTHOR), date=element.get(W_DATE), revision_id=element.get(W_ID),
        )

    def _row_revisions(
        self, tr: Any, tr_pr: Any, story: StoryState, row: TableRow,
        wrapper: Optional[tuple],
    ) -> tuple[Revision, ...]:
        """行上的修订：行被插入 / 删除、行属性变更、行级表格属性例外变更。"""
        revisions: list[Revision] = []
        first_index = self._first_index(p for c in row.cells for p in c.paragraphs)
        if wrapper is not None:
            revisions.append(Revision(
                kind=wrapper[0], where="row", story=story.name, part=story.part, paragraph_index=first_index,
                author=wrapper[1], date=wrapper[2], revision_id=wrapper[3]))
        if tr_pr is not None:
            for tag, kind in REVISION_KINDS.items():
                node = first_child(tr_pr, tag)
                if node is not None:
                    revisions.append(self._revision(kind, "row", node, story, first_index))
            node = first_child(tr_pr, W_TRPRCHANGE)
            if node is not None:
                revisions.append(self._revision("trPrChange", "row", node, story, first_index))
        ex = first_child(first_child(tr, w("tblPrEx")), W_TBLPREXCHANGE)
        if ex is not None:
            revisions.append(self._revision("tblPrExChange", "row", ex, story, first_index))
        return tuple(revisions)

    def _cell_revisions(self, tc_pr: Any, story: StoryState, cell: TableCell) -> tuple[Revision, ...]:
        """单元格上的修订：格被插入 / 删除 / 合并、单元格属性变更。"""
        if tc_pr is None:
            return ()
        first_index = self._first_index(cell.paragraphs)
        revisions = []
        for tag, kind in ((W_CELLINS, "cellIns"), (W_CELLDEL, "cellDel"), (W_CELLMERGE, "cellMerge"),
                          (W_TCPRCHANGE, "tcPrChange")):
            node = first_child(tc_pr, tag)
            if node is not None:
                revisions.append(self._revision(kind, "cell", node, story, first_index))
        return tuple(revisions)

    def _table_revisions(self, tbl: Any, tbl_pr: Any, story: StoryState, table: Table) -> tuple[Revision, ...]:
        revisions = []
        for node, kind in (
            (first_child(tbl_pr, W_TBLPRCHANGE), "tblPrChange"),
            (first_child(first_child(tbl, W_TBLGRID), W_TBLGRIDCHANGE), "tblGridChange"),
        ):
            if node is not None:
                revisions.append(self._revision(kind, "table", node, story, table.first_paragraph))
        return tuple(revisions)


def _merge_origin(rows: tuple[TableRow, ...], row_index: int, col: int) -> Optional[TableCell]:
    """纵向合并（vMerge=continue）的格子指向合并起始格（vMerge=restart）；上面没有起始格时为 None。"""
    for above in range(row_index - 1, -1, -1):
        candidate = next(
            (c for c in rows[above].cells if c.grid_col_start <= col < c.grid_col_start + c.grid_span), None)
        if candidate is None or candidate.v_merge is None:
            return None
        if candidate.v_merge == "restart":
            return candidate
    return None


__all__ = ["REVISION_KINDS", "BlockWalker", "StoryState", "cells_of", "rows_of"]
