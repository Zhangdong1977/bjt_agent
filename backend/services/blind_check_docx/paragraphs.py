"""段落装载：一个 w:p → Paragraph（文字、run、域、超链接、批注锚点、修订、图形对象）。

文字口径见 model.Paragraph 的类说明：w:t 的文字 + 记号字符；域代码不进文字、域结果进；被修订删除的文字
不进文字（留在 ``deleted_runs``）。这里是一次显式的递归下降：w:hyperlink / w:ins / w:sdt / w:fldSimple
这类容器原样下钻，w:r 逐个变成 TextRun。不认识的行内容器也下钻——里面的 run 照常读出来，不丢文字。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Optional

from backend.services.blind_check_docx.drawings import choose_alternate_content
from backend.services.blind_check_docx.model import (
    COLUMN_BREAK_CHAR,
    COMMENT_REFERENCE_CHAR,
    INLINE_OBJECT_CHAR,
    LINE_BREAK_CHAR,
    NOTE_REFERENCE_CHAR,
    PAGE_BREAK_CHAR,
    SOFT_HYPHEN_CHAR,
    TAB_CHAR,
    NON_BREAKING_HYPHEN_CHAR,
    CommentAnchor,
    DeletedText,
    Field,
    Hyperlink,
    Paragraph,
    Revision,
    TextRun,
)
from backend.services.blind_check_docx.styles import ParaContext, parse_rpr
from backend.services.blind_check_docx.xmlutil import (
    MC_ALTERNATE_CONTENT,
    M_OMATH,
    M_OMATHPARA,
    M_T,
    NS_W,
    R_ID,
    W_ANCHOR,
    W_AUTHOR,
    W_BR,
    W_BDO,
    W_CHAR,
    W_COMMENTRANGEEND,
    W_COMMENTRANGESTART,
    W_COMMENTREFERENCE,
    W_CR,
    W_CUSTOMXML,
    W_DATE,
    W_DEL,
    W_DELINSTRTEXT,
    W_DELTEXT,
    W_DIR,
    W_DRAWING,
    W_ENDNOTEREF,
    W_ENDNOTEREFERENCE,
    W_FLDCHAR,
    W_FLDSIMPLE,
    W_FLDCHARTYPE,
    W_FOOTNOTEREF,
    W_FOOTNOTEREFERENCE,
    W_HYPERLINK,
    W_ID,
    W_INSTR,
    W_INSTRTEXT,
    W_INS,
    W_MOVEFROM,
    W_MOVETO,
    W_NO_BREAK_HYPHEN,
    W_NUMPR,
    W_NUMBERINGCHANGE,
    W_OBJECT,
    W_PICT,
    W_PPR,
    W_PPRCHANGE,
    W_R,
    W_PROOFERR,
    W_RPR,
    W_RPRCHANGE,
    W_RUBY,
    W_RUBYBASE,
    W_SECTPRCHANGE,
    W_SDT,
    W_SDTCONTENT,
    W_SMARTTAG,
    W_SOFT_HYPHEN,
    W_SUBDOC,
    W_SYM,
    W_T,
    W_TAB,
    W_TYPE,
    W_PTAB,
    XML_SPACE,
    first_child,
    qn,
    to_int,
)

if TYPE_CHECKING:  # 运行期不导入，避免与 loader 循环引用
    from backend.services.blind_check_docx.loader import Loader, StoryState

#: 包住 run 的修订容器：标签 → 修订种类
_REVISION_TAGS = {W_INS: "ins", W_DEL: "del", W_MOVEFROM: "moveFrom", W_MOVETO: "moveTo"}
_DELETED_KINDS = frozenset({"del", "moveFrom"})  # 这些容器里的文字不进正文文本
_INSERTED_KINDS = frozenset({"ins", "moveTo"})

# (作者, 日期, 修订号)
_Meta = tuple[Optional[str], Optional[str], Optional[str]]
#: 打开中的修订容器：(种类, 作者, 日期, 修订号)
_Revision = tuple[str, Optional[str], Optional[str], Optional[str]]

# 行内可以直接跳过的元素（书签、校对标记、范围端点、权限标记……里面不会有文字）
_INLINE_SKIP = frozenset(
    {W_PROOFERR}
    | {qn(NS_W, name) for name in (
        "bookmarkStart", "bookmarkEnd", "permStart", "permEnd",
        "moveFromRangeStart", "moveFromRangeEnd", "moveToRangeStart", "moveToRangeEnd",
        "customXmlInsRangeStart", "customXmlInsRangeEnd", "customXmlDelRangeStart", "customXmlDelRangeEnd",
        "customXmlMoveFromRangeStart", "customXmlMoveFromRangeEnd", "customXmlMoveToRangeStart",
        "customXmlMoveToRangeEnd",
    )}
)
# 行内容器：下钻到指定子元素（None = 元素本身）
_INLINE_CONTAINERS = {W_SDT: W_SDTCONTENT, W_SMARTTAG: None, W_CUSTOMXML: None, W_DIR: None, W_BDO: None}
# run 里认识、但不产生文字的元素（分页缓存标记、批注回复标记、脚注分隔符、已废弃的日期域片段……）
_RUN_SKIP = frozenset(
    {qn(NS_W, name) for name in (
        "lastRenderedPageBreak", "annotationRef", "separator", "continuationSeparator", "dayShort", "monthShort",
        "yearShort", "dayLong", "monthLong", "yearLong", "pgNum",
    )}
)
_XML_WHITESPACE = " \t\r\n"

_HYPERLINK_FIELD_RE = re.compile(r"^\s*HYPERLINK\s+(.*)$", re.IGNORECASE | re.DOTALL)
# HYPERLINK 域代码里的一个词：开关（\l、\o …）、带引号的串、或裸串
_INSTR_TOKEN_RE = re.compile(r'\s*(\\[A-Za-z]+|"[^"]*"|\'[^\']*\'|\S+)')


def parse_hyperlink_instr(instr: str) -> tuple[Optional[str], Optional[str]]:
    """HYPERLINK 域代码 → ``(目标, 书签)``。

    - ``HYPERLINK "http://…"``：外部目标；
    - ``HYPERLINK \\l "书签"``：本文档里的书签链接（没有目标）；
    - ``HYPERLINK "http://…" \\l "位置"``：目标 + 目标文档里的位置；其余开关（\\o 提示、\\t 目标框架）带的那个
      引号串不是目标。
    """
    match = _HYPERLINK_FIELD_RE.match(instr or "")
    if not match:
        return None, None
    target: Optional[str] = None
    anchor: Optional[str] = None
    pending_switch: Optional[str] = None
    for token in _INSTR_TOKEN_RE.findall(match.group(1)):
        if len(token) > 1 and token[0] == "\\":
            pending_switch = token[1:].lower()
            continue
        quoted = len(token) > 1 and token[0] in "\"'" and token[-1] == token[0]
        value = token[1:-1] if quoted else token
        if pending_switch is not None:
            if pending_switch == "l":
                anchor = value
            pending_switch = None
        elif target is None:
            target = value
    if target is None and anchor is None:
        return None, None
    return target, anchor


def _meta(element: Any) -> _Meta:
    return element.get(W_AUTHOR), element.get(W_DATE), element.get(W_ID)


def _sym_code(value: Optional[str]) -> Optional[int]:
    """w:sym 的字符代码（十六进制，如 F0FC）。"""
    if not value:
        return None
    try:
        code = int(value.strip(), 16)
    except ValueError:
        return None
    return code if 0 <= code <= 0x10FFFF else None


@dataclass
class ParagraphBuilder:
    """把一个 w:p 的行内内容收成文字、run 与各种附件。loader 对每个段落新建一个。"""

    loader: "Loader"
    story: "StoryState"
    index: Optional[int]  # 正文段序号；非正文故事为 None
    context: ParaContext
    block_revision: Optional[_Revision]

    offset: int = 0  # 当前段落文本长度
    pieces: list[str] = field(default_factory=list)
    runs: list[TextRun] = field(default_factory=list)
    deleted: list[DeletedText] = field(default_factory=list)
    revisions: list[Revision] = field(default_factory=list)
    fields: list[Field] = field(default_factory=list)
    field_stack: list[dict[str, Any]] = field(default_factory=list)
    hyperlink_spans: list[list[int]] = field(default_factory=list)  # [超链接下标, 起始位置, 结束位置]
    object_indexes: list[int] = field(default_factory=list)
    comment_ids: set[int] = field(default_factory=set)
    comment_marks: dict[int, dict[str, Optional[int]]] = field(default_factory=dict)
    contains_page_break: bool = False

    # -- 入口 -------------------------------------------------------------------------------

    def build(
        self,
        pel: Any,
        *,
        ppr: Any,
        ordinal: int,
        mark_props: Any,
        ends_section: bool,
        section_index: Optional[int],
        table: Any,
        cell: Any,
    ) -> Paragraph:
        self._walk(pel, None, None)
        text = "".join(self.pieces)
        # 没闭合的域（文件损坏或域跨段落）：按到段末为止算
        while self.field_stack:
            state = self.field_stack.pop()
            result = state["result"] if state["result"] is not None else self.offset
            self.fields.append(Field(instr=state["instr"].strip(), char_start=result, char_end=self.offset))
        for fld in self.fields:  # HYPERLINK 域也算超链接
            if fld.name == "HYPERLINK":
                self._hyperlink_from_field(fld, text)
        hyperlinks = []
        for hl_index, start, end in self.hyperlink_spans:  # end 是 w:hyperlink 元素收尾时的位置
            final = replace(self.loader.hyperlinks[hl_index], char_end=end, display_text=text[start:end])
            self.loader.hyperlinks[hl_index] = final
            hyperlinks.append(final)
        for comment_id, mark in self.comment_marks.items():
            if mark.get("start") is not None or mark.get("end") is not None or mark.get("ref") is not None:
                self.loader.comment_anchors.setdefault(comment_id, []).append(
                    CommentAnchor(
                        comment_id=comment_id,
                        story=self.story.name,
                        part=self.story.part,
                        paragraph_index=self.index,
                        char_start=mark.get("start"),
                        char_end=mark.get("end"),
                        reference_offset=mark.get("ref"),
                    )
                )
        mark_revision = self._paragraph_revisions(ppr, text)
        self.loader.revisions.extend(self.revisions)
        return Paragraph(
            story=self.story.name,
            index=self.index,
            index_in_story=ordinal,
            text=text,
            runs=tuple(self.runs),
            props=self.context.props,
            style_id=self.context.style_id,
            style_name=self.context.style_name,
            style_chain=self.context.style_chain,
            mark_props=mark_props,
            part=self.story.part,
            section_index=section_index,
            ends_section=ends_section,
            table_index=table.index if table is not None else None,
            row_index=cell.row_index if cell is not None else None,
            cell=cell,
            textbox_id=self.story.textbox_id,
            deleted_runs=tuple(self.deleted),
            revisions=tuple(self.revisions),
            mark_revision=mark_revision,
            block_revision=self.block_revision[0] if self.block_revision is not None else None,
            fields=tuple(self.fields),
            hyperlinks=tuple(hyperlinks),
            comment_ids=tuple(sorted(self.comment_ids)),
            object_indexes=tuple(self.object_indexes),
            contains_page_break=self.contains_page_break,
            formats=self.loader.formats,
            ppr=ppr,
        )

    # -- 行内递归下降 -----------------------------------------------------------------------

    def _walk(self, container: Any, revision: Optional[_Revision], hyperlink_index: Optional[int]) -> None:
        walk = self._walk
        for el in container:
            tag = el.tag
            if tag == W_R:
                self._run(el, revision, hyperlink_index)
            elif tag == W_PPR:
                continue
            elif tag == W_HYPERLINK:
                self._walk_hyperlink(el, revision)
            elif tag in _REVISION_TAGS:
                walk(el, (_REVISION_TAGS[tag],) + _meta(el), hyperlink_index)
            elif tag == W_FLDSIMPLE:
                position = len(self.fields)
                fld = Field(instr=(el.get(W_INSTR) or "").strip(), char_start=self.offset, char_end=self.offset, simple=True)
                self.fields.append(fld)
                walk(el, revision, hyperlink_index)
                self.fields[position] = replace(fld, char_end=self.offset)
            elif tag in _INLINE_SKIP:
                continue
            elif tag == W_COMMENTRANGESTART:
                comment_id = to_int(el.get(W_ID))
                if comment_id is not None:
                    self.comment_ids.add(comment_id)
                    self.comment_mark(comment_id)["start"] = self.offset
            elif tag == W_COMMENTRANGEEND:
                comment_id = to_int(el.get(W_ID))
                if comment_id is not None:
                    self.comment_ids.add(comment_id)
                    self.comment_mark(comment_id)["end"] = self.offset
            elif tag in _INLINE_CONTAINERS:
                inner = _INLINE_CONTAINERS[tag]
                inner_el = first_child(el, inner) if inner is not None else el
                if inner_el is not None:
                    walk(inner_el, revision, hyperlink_index)
            elif tag == MC_ALTERNATE_CONTENT:
                branch = choose_alternate_content(el)
                if branch is not None:
                    walk(branch, revision, hyperlink_index)
            elif tag == M_OMATHPARA or tag == M_OMATH:
                self._math(el)
            elif tag == W_RUBY:
                base = first_child(el, W_RUBYBASE)  # 拼音指南：基文是正文，注音（w:rt）不进文字
                if base is not None:
                    walk(base, revision, hyperlink_index)
                self.loader.count("ruby")
            elif tag == W_SUBDOC:
                self.loader.count("subDoc")
            else:
                # 不认识的行内元素：记一笔，并继续下钻——里面的 run 照常读出来，不丢文字
                self.loader.note_unknown(tag)
                if len(el):
                    walk(el, revision, hyperlink_index)

    def _run(self, r: Any, revision: Optional[_Revision], hyperlink_index: Optional[int]) -> None:
        loader = self.loader
        rpr = first_child(r, W_RPR)
        direct = parse_rpr(rpr, loader.formats.unknown)
        char_style = direct.get("r_style")
        props, sources = loader.formats.run_format(self.context, char_style, direct)
        kind = revision[0] if revision is not None else None
        deleted = kind in _DELETED_KINDS
        pieces: list[str] = []
        start = self.offset
        field_stack = self.field_stack

        def position() -> int:
            """本 run 内到目前为止的文字在段落里的结束位置（给域分隔符、对象占位记号、批注引用用）。"""
            return start + sum(len(piece) for piece in pieces)

        for child in r:
            tag = child.tag
            if tag == W_T or tag == W_DELTEXT:
                text = child.text or ""
                if len(child):
                    # 文字里夹着子节点（DTD 自定义实体的引用——解析器不展开实体，防「十亿笑声」）：取不到那部分文字
                    loader.count("unresolved_entities")
                if text and child.get(XML_SPACE) != "preserve":
                    # 没声明 xml:space="preserve" 的 w:t，首尾空白按 Word 的做法去掉（内部的空白保留）
                    stripped = text.strip(_XML_WHITESPACE)
                    if stripped != text:
                        loader.count("stripped_text")
                    text = stripped
                if text:
                    pieces.append(text)
            elif tag == W_TAB or tag == W_PTAB:
                pieces.append(TAB_CHAR)
            elif tag == W_BR:
                break_type = child.get(W_TYPE)
                if break_type == "page":
                    pieces.append(PAGE_BREAK_CHAR)
                    self.contains_page_break = True
                elif break_type == "column":
                    pieces.append(COLUMN_BREAK_CHAR)
                else:
                    pieces.append(LINE_BREAK_CHAR)
            elif tag == W_CR:
                pieces.append(LINE_BREAK_CHAR)
            elif tag == W_INSTRTEXT or tag == W_DELINSTRTEXT:
                if field_stack:
                    field_stack[-1]["instr"] += child.text or ""
            elif tag == W_FLDCHAR:
                self._field_char(child.get(W_FLDCHARTYPE), position())
            elif tag == W_DRAWING or tag == W_PICT or tag == W_OBJECT or tag == MC_ALTERNATE_CONTENT:
                indexes, inline = loader.add_objects(child, self.story, self.index, position())
                self.object_indexes.extend(indexes)
                if inline and not deleted:
                    pieces.append(INLINE_OBJECT_CHAR)
            elif tag == W_FOOTNOTEREFERENCE or tag == W_ENDNOTEREFERENCE or tag == W_FOOTNOTEREF or tag == W_ENDNOTEREF:
                pieces.append(NOTE_REFERENCE_CHAR)
            elif tag == W_COMMENTREFERENCE:
                comment_id = to_int(child.get(W_ID))
                if comment_id is not None:
                    self.comment_ids.add(comment_id)
                    self.comment_mark(comment_id)["ref"] = position()
                pieces.append(COMMENT_REFERENCE_CHAR)
            elif tag == W_NO_BREAK_HYPHEN:
                pieces.append(NON_BREAKING_HYPHEN_CHAR)
            elif tag == W_SOFT_HYPHEN:
                pieces.append(SOFT_HYPHEN_CHAR)
            elif tag == W_SYM:
                code = _sym_code(child.get(W_CHAR))
                if code is not None:
                    pieces.append(chr(code))
            elif tag == W_RPR or tag in _RUN_SKIP:
                continue
            elif tag == W_SUBDOC:
                loader.count("subDoc")
            else:
                loader.note_unknown(tag)

        text = "".join(pieces)
        end = start + len(text)
        if deleted:
            # 被删除 / 移走的文字不进正文文本；位置记成它原本所在处
            self.deleted.append(
                DeletedText(text=text, char_offset=start, kind=kind, author=revision[1], date=revision[2]))
            self._add_revision(kind, "run", start, start, text, revision[1:])
        else:
            if text:
                self.pieces.append(text)
            self.offset = end
            if kind in _INSERTED_KINDS:
                self._add_revision(kind, "run", start, end, text, revision[1:])
        change = first_child(rpr, W_RPRCHANGE) if rpr is not None else None
        if change is not None:
            self._add_revision("rPrChange", "run", start, end, None, _meta(change))
        self.runs.append(
            TextRun(
                text=text,
                char_start=start,
                char_end=start if deleted else end,
                props=props,
                char_style_id=char_style,
                char_style_name=loader.formats.styles.name_of(char_style),
                prop_sources=sources,
                revision=kind if kind in _INSERTED_KINDS else None,
                hyperlink_index=hyperlink_index,
                element=r,
            )
        )

    def _field_char(self, kind: Optional[str], position: int) -> None:
        if kind == "begin":
            self.field_stack.append({"instr": "", "result": None})
        elif kind == "separate":
            if self.field_stack:
                self.field_stack[-1]["result"] = position
        elif kind == "end":
            if self.field_stack:
                state = self.field_stack.pop()
                result = state["result"] if state["result"] is not None else position
                self.fields.append(Field(instr=state["instr"].strip(), char_start=result, char_end=position))

    def _math(self, el: Any) -> None:
        """公式（Office Math）：把里面的文字（m:t）当成一个没有直接格式的 run。"""
        text = "".join(node.text or "" for node in el.iter(M_T))
        if not text:
            return
        props, sources = self.loader.formats.run_format(self.context, None, {})
        start = self.offset
        self.pieces.append(text)
        self.offset = start + len(text)
        self.runs.append(
            TextRun(text=text, char_start=start, char_end=self.offset, props=props, prop_sources=sources, element=el))

    def comment_mark(self, comment_id: int) -> dict[str, Optional[int]]:
        """某条批注在本段里的锚点记录（没有就建一个）；loader 用它登记段落之间的批注范围端点。"""
        mark = self.comment_marks.get(comment_id)
        if mark is None:
            mark = {}
            self.comment_marks[comment_id] = mark
        return mark

    def _open_hyperlink(self, el: Any) -> int:
        loader = self.loader
        rel_id = el.get(R_ID)
        target = None
        if rel_id is not None:
            relation = self.story.rels.get(rel_id) if self.story.rels is not None else None
            if relation is None:
                loader.count("missing_hyperlink_rel")
            else:
                target = relation.target if relation.external else (relation.resolved or relation.target)
        index = len(loader.hyperlinks)
        loader.hyperlinks.append(
            Hyperlink(
                target=target,
                anchor=el.get(W_ANCHOR) or None,
                paragraph_index=self.index,
                story=self.story.name,
                part=self.story.part,
                char_start=self.offset,
                rel_id=rel_id,
            )
        )
        self.hyperlink_spans.append([index, self.offset, self.offset])
        return index

    def _walk_hyperlink(self, el: Any, revision: Optional[_Revision]) -> None:
        """w:hyperlink 元素：里面的 run 照常读，并记下链接在段落文本里的范围（到元素收尾为止）。"""
        index = self._open_hyperlink(el)
        self._walk(el, revision, index)
        self.hyperlink_spans[-1][2] = self.offset

    def _hyperlink_from_field(self, fld: Field, text: str) -> None:
        target, anchor = parse_hyperlink_instr(fld.instr)
        if target is None and anchor is None:
            return
        index = len(self.loader.hyperlinks)
        self.loader.hyperlinks.append(
            Hyperlink(
                target=target,
                anchor=anchor,
                display_text=text[fld.char_start:fld.char_end],
                paragraph_index=self.index,
                story=self.story.name,
                part=self.story.part,
                char_start=fld.char_start,
                char_end=fld.char_end,
                via_field=True,
            )
        )
        for position, run in enumerate(self.runs):
            if (
                run.hyperlink_index is None
                and run.char_end > run.char_start
                and fld.char_start <= run.char_start
                and run.char_end <= fld.char_end
            ):
                self.runs[position] = replace(run, hyperlink_index=index)

    # -- 修订 -------------------------------------------------------------------------------

    def _add_revision(
        self,
        kind: str,
        where: str,
        char_start: Optional[int],
        char_end: Optional[int],
        text: Optional[str],
        meta: _Meta,
    ) -> None:
        self.revisions.append(
            Revision(
                kind=kind,
                where=where,
                story=self.story.name,
                part=self.story.part,
                paragraph_index=self.index,
                char_start=char_start,
                char_end=char_end,
                text=text,
                author=meta[0],
                date=meta[1],
                revision_id=meta[2],
            )
        )

    def _paragraph_revisions(self, ppr: Any, text: str) -> Optional[str]:
        """段落级 / 段落标记上的修订痕迹；返回段落标记的修订种类。"""
        mark_revision = None
        if self.block_revision is not None:
            self._add_revision(
                self.block_revision[0], "block", 0, len(text), text, self.block_revision[1:])
        if ppr is None:
            return mark_revision
        for node, kind, where in (
            (first_child(ppr, W_PPRCHANGE), "pPrChange", "paragraph"),
            (first_child(ppr, W_SECTPRCHANGE), "sectPrChange", "section"),
            (first_child(first_child(ppr, W_NUMPR), W_NUMBERINGCHANGE), "numberingChange", "paragraph"),
        ):
            if node is not None:
                self._add_revision(kind, where, None, None, None, _meta(node))
        mark_rpr = first_child(ppr, W_RPR)
        if mark_rpr is not None:
            for tag, kind in _REVISION_TAGS.items():
                node = first_child(mark_rpr, tag)
                if node is not None:
                    mark_revision = kind
                    self._add_revision(kind, "mark", 0, len(text), None, _meta(node))
            change = first_child(mark_rpr, W_RPRCHANGE)
            if change is not None:
                self._add_revision("rPrChange", "mark", 0, len(text), None, _meta(change))
        return mark_revision


__all__ = ["ParagraphBuilder", "parse_hyperlink_instr"]
