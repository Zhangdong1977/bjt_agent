"""load_docx：把一个 .docx 文件读成 DocxDocument（本包的唯一入口）。

装载顺序：打开压缩包并校验 → 主文档部件 → styles / numbering / settings / theme → 走正文
（段落、表格、文本框、节，见 blocks.py）→ 页眉页脚 → 脚注尾注 → 批注 → 文档属性 → 汇总 warnings。

段序号口径：正文里的每个 w:p 按文档顺序从 1 起——表格单元格里的算、内容控件（w:sdt）里的算、
被修订插入 / 删除的也算；文本框里的不算（它们是独立的故事，见 TextBox）。
打不开、不是 OOXML、缺主文档部件、XML 损坏 → 抛 DocxLoadError；未知构造 → 进 warnings。
"""

from __future__ import annotations

import logging
import os
import re
import zipfile
from dataclasses import replace
from typing import Any, Optional

from backend.services.blind_check_docx.blocks import BlockWalker, StoryState
from backend.services.blind_check_docx.drawings import ObjectContext, parse_objects
from backend.services.blind_check_docx.errors import DocxLoadError
from backend.services.blind_check_docx.model import (
    MAIN,
    Background,
    Color,
    Comment,
    CommentAnchor,
    Comments,
    DocxDocument,
    DrawingObject,
    HeaderFooterRef,
    Hyperlink,
    Paragraph,
    Revision,
    Revisions,
    StoryPart,
    TextBox,
)
from backend.services.blind_check_docx.numbering import parse_numbering
from backend.services.blind_check_docx.parts import (
    ContentTypes,
    RelationshipSet,
    list_media,
    parse_app_properties,
    parse_core_properties,
    parse_custom_properties,
    parse_settings,
    parse_theme,
)
from backend.services.blind_check_docx.sections import parse_section
from backend.services.blind_check_docx.styles import FormatResolver, StyleTable
from backend.services.blind_check_docx.xmlutil import (
    NS_O,
    NS_V,
    REL_COMMENTS,
    REL_ENDNOTES,
    REL_FOOTER,
    REL_FOOTNOTES,
    REL_HEADER,
    REL_NUMBERING,
    REL_OFFICE_DOCUMENT,
    REL_SETTINGS,
    REL_STYLES,
    REL_THEME,
    STRICT_NS_W,
    W_BACKGROUND,
    W_BODY,
    W_COMMENT,
    W_DOCDEFAULTS,
    W_DOCUMENT,
    W_ENDNOTE,
    W_FOOTERREFERENCE,
    W_FOOTNOTE,
    W_HEADERREFERENCE,
    W_ID,
    W_PPR,
    W_PPRDEFAULT,
    W_RPR,
    W_RPRDEFAULT,
    W_SECTPR,
    W_TYPE,
    display_tag,
    first_child,
    hex_color,
    normalize_part_name,
    parse_xml,
    qn,
    rels_part_name,
    to_int,
    w,
)

logger = logging.getLogger(__name__)

_R_ID = qn("http://schemas.openxmlformats.org/officeDocument/2006/relationships", "id")
_O_RELID = qn(NS_O, "relid")
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_SCHEME_ALIASES = {"tx1": "text1", "bg1": "background1", "tx2": "text2", "bg2": "background2"}
_WATERMARK_NAME = re.compile(r"watermark|水印", re.IGNORECASE)

#: 只计数、最后各汇总成一条 warning 的「没完整读取」事项
_NOTES = {
    "altChunk": "文档含 %d 处 altChunk（从外部文件引入、尚未并入正文的内容块），这部分内容未读取",
    "ruby": "%d 处拼音指南（w:ruby）：基文已计入正文，注音文字未计入",
    "subDoc": "%d 处子文档引用（w:subDoc）：子文档的内容不在本文件里，未读取",
    "stripped_text": '%d 处 w:t 没有声明 xml:space="preserve"，首尾空白已按 Word 的做法去掉',
    "missing_hyperlink_rel": "%d 个超链接的关系不存在，目标未知",
    "sect_pr_outside_main": "%d 处 w:sectPr 出现在正文以外的部件里，已忽略",
    "object_error": "%d 个图形对象解析失败，已跳过",
    "hyperlink_no_target": "%d 个超链接既没有目标也没有书签（文件不完整）",
    "unresolved_entities": "%d 处文字里有未解析的实体引用（文档自带 DTD 实体时不展开），这部分文字未读取",
    "missing_image_part": "%d 个图形引用的图片在压缩包里不存在（图片已丢失）",
}


def load_docx(path: Any) -> DocxDocument:
    """把一个 .docx 文件读成文档模型。

    抛 ``DocxLoadError``：文件不存在 / 不是 docx（.doc、RTF、PDF、Excel、PPT…）/ 缺主文档部件 /
    XML 损坏 / Strict OOXML（暂不支持）。其余问题都写进 ``DocxDocument.warnings``。
    """
    path_str = os.fsdecode(os.fspath(path))
    if not os.path.isfile(path_str):
        raise DocxLoadError("文件不存在：%s" % path_str, path=path_str)
    try:
        with open(path_str, "rb") as handle:
            head = handle.read(8)
    except OSError as exc:
        raise DocxLoadError("文件无法读取（%s）" % exc, path=path_str) from exc
    _check_container(head, path_str)
    try:
        archive = zipfile.ZipFile(path_str)
    except (zipfile.BadZipFile, OSError, EOFError) as exc:
        raise DocxLoadError(
            "文件不是有效的 docx（压缩包打不开：%s）。请用 Word 重新另存为 .docx 后再试" % exc, path=path_str
        ) from exc
    with archive:
        try:
            return Loader(path_str, archive).load()
        except DocxLoadError:
            raise
        except Exception as exc:  # 没预料到的结构问题也收成可读错误，不让调用方吃到原始异常
            logger.exception("docx 装载时出现未预料的异常：%s", path_str)
            raise DocxLoadError(
                "文档结构无法识别（%s：%s）。请用 Word 打开后另存为 .docx 再试" % (type(exc).__name__, exc),
                path=path_str,
            ) from exc


def _check_container(head: bytes, path: str) -> None:
    """按文件头判断是不是 docx（zip），不是就给出具体原因。"""
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return
    suggestion = "请在 Word 里「另存为」.docx 后再上传"
    if not head:
        raise DocxLoadError("文件是空的，不是 docx 文档", path=path)
    if head[:8] == _OLE_MAGIC:
        raise DocxLoadError("这不是 docx 文件：看起来是旧版 .doc（或加了密的文档）。" + suggestion, path=path)
    if head[:5] == b"{\\rtf":
        raise DocxLoadError("这不是 docx 文件：是 RTF 文档。" + suggestion, path=path)
    if head[:4] == b"%PDF":
        raise DocxLoadError("这不是 docx 文件：是 PDF 文档。" + suggestion, path=path)
    if head[:3] == b"\xef\xbb\xbf" or head.lstrip()[:1] == b"<":
        raise DocxLoadError("这不是 docx 文件：是 XML / 网页文本。请确认上传的是 Word 保存的 .docx", path=path)
    raise DocxLoadError("不是有效的 docx 文件（不是 OOXML 压缩包）。本期只支持 .docx，" + suggestion, path=path)


class Loader(BlockWalker):
    """装载器：一个实例对应一个文件。入口是 ``load()``，其余方法只在装载过程中互相调用。"""

    def __init__(self, path: str, archive: zipfile.ZipFile) -> None:
        self.path = path
        self._archive = archive
        self._zip_names = {info.filename for info in archive.infolist()}
        self._name_map = {normalize_part_name(name): name for name in self._zip_names}
        self._rels_cache: dict[str, RelationshipSet] = {}
        self.warnings: list[str] = []
        self._counts: dict[str, int] = {}
        self._unknown: dict[str, int] = {}
        # 装载结果
        self.formats = FormatResolver()
        self.paragraphs: list[Paragraph] = []  # 正文故事
        self.tables: list[Any] = []
        self.textboxes: list[TextBox] = []
        self.objects: list[DrawingObject] = []
        self.hyperlinks: list[Hyperlink] = []
        self.revisions: list[Revision] = []
        self.comment_anchors: dict[int, list[CommentAnchor]] = {}
        self._story_parts: dict[str, StoryPart] = {}
        self._section_breaks: list[tuple[int, Any]] = []  # (正文段序号, w:sectPr)
        self._settings = parse_settings(None)

    # -- 记 warnings ------------------------------------------------------------------------

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def count(self, key: str) -> None:
        self._counts[key] = self._counts.get(key, 0) + 1

    def note_unknown(self, tag: Any) -> None:
        if isinstance(tag, str):
            self._unknown[tag] = self._unknown.get(tag, 0) + 1

    # -- 压缩包小工具 -----------------------------------------------------------------------

    def _zip_name(self, part: str) -> Optional[str]:
        """包内部件名 → zip 里的条目名（找不到为 None）。"""
        return part if part in self._zip_names else self._name_map.get(part)

    def _read(self, part: str) -> bytes:
        try:
            return self._archive.read(part)
        except (zipfile.BadZipFile, EOFError, RuntimeError, OSError, NotImplementedError) as exc:
            raise DocxLoadError(
                "文档部件 %s 读取失败，文件可能已损坏（%s）" % (part, exc), path=self.path, part=part) from exc

    def _parse(self, part: str) -> Any:
        return parse_xml(self._read(part), part=part, path=self.path)

    def _rels_for(self, part: str) -> RelationshipSet:
        cached = self._rels_cache.get(part)
        if cached is not None:
            return cached
        rels_name = self._zip_name(rels_part_name(part))
        result = RelationshipSet(part, self._parse(rels_name) if rels_name is not None else None)
        self._rels_cache[part] = result
        return result

    def _linked(self, rels: RelationshipSet, suffix: str) -> tuple[Optional[str], Optional[Any]]:
        """按关系类型后缀找到部件并解析：``(部件名, 根元素)``；没有这种关系则 ``(None, None)``。

        关系在、部件在压缩包里不存在：给出 warning，返回 ``(部件名, None)``——部件名留给调用方区分
        「没有这个部件」和「部件坏了」。
        """
        relation = rels.first_by_type(suffix)
        if relation is None or not relation.resolved:
            return None, None
        zip_name = self._zip_name(relation.resolved)
        if zip_name is None:
            self.warn("关系指向的部件 %s 在压缩包里不存在，相关内容按缺失处理" % relation.resolved)
            return relation.resolved, None
        return relation.resolved, self._parse(zip_name)

    def _props_root(self, rels: RelationshipSet, suffix: str, fallback: str) -> Any:
        """文档属性部件的根元素：先按关系类型找，找不到用约定名字；都没有返回 None。"""
        relation = rels.first_by_type(suffix)
        part = relation.resolved if relation is not None and relation.resolved else fallback
        zip_name = self._zip_name(part) if part else None
        return self._parse(zip_name) if zip_name is not None else None

    # -- 入口 -------------------------------------------------------------------------------

    def load(self) -> DocxDocument:
        if "[Content_Types].xml" not in self._zip_names:
            raise DocxLoadError(
                "不是 OOXML 文档：压缩包里没有 [Content_Types].xml。本期只支持 .docx，.doc 请先另存为 .docx",
                path=self.path,
            )
        content_types = ContentTypes(self._parse("[Content_Types].xml"))
        root_rels = self._rels_for("")
        doc_part = self._main_part(root_rels)
        content_type = content_types.of(doc_part) or ""
        if "spreadsheetml" in content_type:
            raise DocxLoadError("这是 Excel 工作簿，不是 Word 文档", path=self.path)
        if "presentationml" in content_type:
            raise DocxLoadError("这是 PowerPoint 演示文稿，不是 Word 文档", path=self.path)
        root = self._parse(doc_part)
        if root.tag == "{%s}document" % STRICT_NS_W:
            raise DocxLoadError("暂不支持 Strict OOXML 格式的文档，请用 Word 另存为普通的 .docx", path=self.path)
        if root.tag != W_DOCUMENT:
            raise DocxLoadError("不是 Word 文档：主文档部件的根元素是 %s" % display_tag(root.tag), path=self.path)

        doc_rels = self._rels_for(doc_part)
        _styles_part, styles_root = self._linked(doc_rels, REL_STYLES)
        _numbering_part, numbering_root = self._linked(doc_rels, REL_NUMBERING)
        _settings_part, settings_root = self._linked(doc_rels, REL_SETTINGS)
        theme_part, theme_root = self._linked(doc_rels, REL_THEME)
        if styles_root is None and _styles_part is None:
            self.warn("文档没有样式部件（styles.xml），格式只能按直接格式与文档默认值解析")
        styles = StyleTable(styles_root)
        numbering = parse_numbering(numbering_root, self._unknown)
        for message in numbering.parse_warnings:
            self.warn("编号定义：" + message)
        self._settings = parse_settings(settings_root)
        theme = parse_theme(theme_root, theme_part, self.warn) if theme_root is not None else None
        defaults_rpr, defaults_ppr = _doc_defaults(styles_root)
        self.formats = FormatResolver(
            styles=styles,
            theme=theme,
            numbering=numbering,
            doc_defaults_rpr=defaults_rpr,
            doc_defaults_ppr=defaults_ppr,
            east_asian_lang=_east_asian_lang(self._settings, styles, defaults_rpr),
            warn=self.warn,
        )

        body = first_child(root, W_BODY)
        if body is None:
            raise DocxLoadError("文档已损坏：主文档部件里没有正文（w:body）", path=self.path)
        main = StoryState(name=MAIN, part=None, rels=doc_rels, paragraphs=[])
        self.paragraphs = main.paragraphs
        self._walk_blocks(body, story=main, table=None, cell=None, block_revision=None)
        body_sect_pr = None
        for child in body:
            if child.tag == W_SECTPR:
                body_sect_pr = child

        sections = self._build_sections(doc_rels, body_sect_pr)  # 页眉页脚部件在这里一并装载
        story_parts = list(self._story_parts.values()) + self._note_parts(doc_rels)
        comments = self._build_comments(doc_rels)
        return DocxDocument(
            path=self.path,
            paragraphs=tuple(self.paragraphs),
            sections=sections,
            tables=tuple(self.tables),
            textboxes=tuple(self.textboxes),
            story_parts=tuple(story_parts),
            numbering=numbering,
            comments=comments,
            revisions=_summarize_revisions(self.revisions),
            hyperlinks=tuple(self.hyperlinks),
            objects=self._finish_objects(),
            media_parts=list_media(
                ((info.filename, info.file_size) for info in self._archive.infolist()), content_types),
            core_properties=parse_core_properties(
                self._props_root(root_rels, "/metadata/core-properties", "docProps/core.xml")),
            app_properties=parse_app_properties(
                self._props_root(root_rels, "/extended-properties", "docProps/app.xml")),
            custom_properties=parse_custom_properties(
                self._props_root(root_rels, "/custom-properties", "docProps/custom.xml")),
            settings=self._settings,
            background=self._background(root, doc_rels),
            doc_defaults=self.formats.doc_defaults,
            styles=styles,
            theme=theme,
            formats=self.formats,
            warnings=self._final_warnings(comments),
        )

    def _main_part(self, root_rels: RelationshipSet) -> str:
        relation = root_rels.first_by_type(REL_OFFICE_DOCUMENT)
        if relation is not None and relation.resolved:
            if self._zip_name(relation.resolved) is None:
                raise DocxLoadError(
                    "文档已损坏：主文档部件 %s 在压缩包里不存在" % relation.resolved, path=self.path)
            return relation.resolved
        if self._zip_name("word/document.xml") is not None:
            self.warn("压缩包的根关系里没有主文档关系，按 word/document.xml 读取")
            return "word/document.xml"
        raise DocxLoadError(
            "不是 OOXML 文档：压缩包里没有主文档部件（word/document.xml）。本期只支持 .docx，.doc 请先另存为 .docx",
            path=self.path,
        )

    # -- 图形对象与文本框 -------------------------------------------------------------------

    def add_objects(self, element: Any, story: StoryState, paragraph_index: Optional[int], offset: int) -> tuple[list[int], bool]:
        """段落里遇到 w:drawing / w:pict / w:object：登记图形对象，建其中的文本框。

        返回 ``(对象下标, 是否在段落文本里占一个记号字符)``。
        """
        rels = story.rels

        def image_part(rel_id: Optional[str]) -> Optional[str]:
            """图片关系 → 媒体部件名；关系不存在或部件在压缩包里丢失时为 None（后者记一笔）。"""
            relation = rels.get(rel_id) if rels is not None and rel_id is not None else None
            if relation is None or relation.resolved is None:
                return None
            if self._zip_name(relation.resolved) is None:
                self.count("missing_image_part")
                return None
            return relation.resolved

        try:
            objects, inline = parse_objects(
                element,
                ObjectContext(
                    story=story.name, part=story.part, paragraph_index=paragraph_index, offset=offset,
                    image_part=image_part,
                ),
            )
        except Exception:  # 单个图形解析失败不影响整份文档
            logger.exception("图形对象解析失败（%s）", story.part or "正文")
            self.count("object_error")
            return [], False
        indexes: list[int] = []
        for obj in objects:
            index = len(self.objects)
            self.objects.append(obj)
            indexes.append(index)
            if obj.txbx_content is not None:
                box = self.build_textbox(obj.txbx_content, story, paragraph_index)
                self.objects[index] = replace(obj, textbox_id=box.id, textbox_text=box.text)
        return indexes, inline

    def build_textbox(self, content: Any, anchor_story: StoryState, anchor_paragraph: Optional[int]) -> TextBox:
        """建一个文本框：框内段落是独立故事（story=textbox），不计入正文段序号。"""
        box = TextBox(
            id=len(self.textboxes) + 1, story=anchor_story.name, part=anchor_story.part,
            anchor_paragraph=anchor_paragraph, parent_textbox=anchor_story.textbox_id,
        )
        self.textboxes.append(box)  # 先登记：框中框要引用它的序号
        state = StoryState(
            name="textbox", part=anchor_story.part, rels=anchor_story.rels, paragraphs=[], textbox_id=box.id)
        self._walk_blocks(content, story=state, table=None, cell=None, block_revision=None)
        box.paragraphs = tuple(state.paragraphs)
        return box

    def _finish_objects(self) -> tuple[DrawingObject, ...]:
        """把组合成员的负深度换成所属组合的下标，补主题色，标出像水印的形状。"""
        objects = list(self.objects)
        open_groups: list[tuple[int, int]] = []  # (组合对象下标, 它的成员所在的深度)
        for index, obj in enumerate(objects):
            depth = -obj.parent_group if obj.parent_group is not None and obj.parent_group < 0 else 0
            if depth:
                while open_groups and open_groups[-1][1] > depth:
                    open_groups.pop()
                parent = open_groups[-1][0] if open_groups and open_groups[-1][1] == depth else None
                objects[index] = obj = replace(obj, parent_group=parent)
            if obj.kind == "group":
                open_groups.append((index, depth + 1))
        members: dict[int, list[int]] = {}
        for index, obj in enumerate(objects):
            if obj.parent_group is not None:
                members.setdefault(obj.parent_group, []).append(index)
        finished = []
        for index, obj in enumerate(objects):
            if obj.kind == "group" and not obj.group_members:
                obj = replace(obj, group_members=tuple(members.get(index, ())))
            obj = self._object_colors(obj)
            finished.append(replace(obj, watermark_like=_looks_like_watermark(obj)))
        return tuple(finished)

    def _object_colors(self, obj: DrawingObject) -> DrawingObject:
        """图形轮廓 / 填充引用的主题色 → 具体颜色（算不出就保留主题色名）。"""
        for attribute in ("line", "fill"):
            style = getattr(obj, attribute)
            if style is None or style.color is not None or not style.theme_color:
                continue
            rgb = self.formats.theme_color_rgb(_scheme_to_theme(style.theme_color))
            if rgb is not None:
                obj = replace(obj, **{attribute: replace(style, color=rgb, theme_color=None)})
        return obj

    # -- 节 / 页眉页脚 / 脚注尾注 / 批注 ------------------------------------------------------

    def _build_sections(self, doc_rels: RelationshipSet, body_sect_pr: Any) -> tuple:
        """按出现顺序建节，并解析页眉页脚引用（本节没写的沿用前一节）。"""
        specs = list(self._section_breaks) + [(len(self.paragraphs), body_sect_pr)]
        sections = []
        last: dict[tuple[str, str], tuple[StoryPart, int]] = {}
        start = 1
        for index, (end_index, sect_pr) in enumerate(specs):
            if sect_pr is None:
                self.warn("正文末尾没有节属性（w:sectPr），最后一节按缺省页面设置处理")
            empty = start > end_index
            fields: dict[str, Any] = {
                "start_paragraph": None if empty else start,
                "end_paragraph": None if empty else end_index,
                "even_and_odd_headers": self._settings.even_and_odd_headers is True,
            }
            if sect_pr is not None:
                for kind, tag in (("header", W_HEADERREFERENCE), ("footer", W_FOOTERREFERENCE)):
                    refs = {ref_type: None for ref_type in ("default", "first", "even")}
                    for ref_el in sect_pr:
                        if ref_el.tag != tag:
                            continue
                        ref_type = ref_el.get(W_TYPE) or "default"
                        part = self._story_part(doc_rels, ref_el.get(_R_ID), kind)
                        if part is None:
                            self.count("missing_story_part")
                            continue
                        refs[ref_type] = HeaderFooterRef(part=part)
                        last[(kind, ref_type)] = (part, index)
                    for ref_type, ref in refs.items():
                        if ref is None and (kind, ref_type) in last:
                            origin_part, origin_index = last[(kind, ref_type)]
                            refs[ref_type] = HeaderFooterRef(
                                part=origin_part, inherited=True, inherited_from=origin_index)
                        fields["%s_%s" % (kind, ref_type)] = refs[ref_type]
                sections.append(replace(parse_section(sect_pr, index), **fields))
            else:
                sections.append(replace(parse_section(None, index), **fields))
            start = end_index + 1
        if self._counts.get("missing_story_part"):
            self.warn("%d 个页眉 / 页脚引用指向的部件不存在，对应页眉页脚按空处理" % self._counts["missing_story_part"])
        # 包里有、但没有任何一节引用的页眉页脚部件：Word 不会显示它们，这里也不计入——但要留个话
        unreferenced = sorted(
            {relation.resolved for suffix in (REL_HEADER, REL_FOOTER) for relation in doc_rels.by_type(suffix)
             if relation.resolved and relation.resolved not in self._story_parts})
        if unreferenced:
            self.warn("有 %d 个页眉 / 页脚部件没有被任何节引用（%s），不计入文档" % (
                len(unreferenced), "、".join(unreferenced[:5])))
        return tuple(sections)

    def _story_part(self, rels: RelationshipSet, rel_id: Optional[str], story_name: str) -> Optional[StoryPart]:
        """按关系 id 装载页眉 / 页脚部件（同一部件只装一次）。"""
        relation = rels.get(rel_id) if rel_id else None
        if relation is None or relation.resolved is None:
            return None
        part = relation.resolved
        cached = self._story_parts.get(part)
        if cached is not None:
            return cached
        zip_name = self._zip_name(part)
        if zip_name is None:
            return None
        state = StoryState(story_name, part, self._rels_for(part), [])
        objects_before, tables_before = len(self.objects), len(self.tables)
        self._walk_blocks(self._parse(zip_name), story=state, table=None, cell=None, block_revision=None)
        story_part = StoryPart(
            part=part, story=story_name, paragraphs=tuple(state.paragraphs),
            object_count=len(self.objects) - objects_before, table_count=len(self.tables) - tables_before,
        )
        self._story_parts[part] = story_part
        return story_part

    def _note_parts(self, doc_rels: RelationshipSet) -> list[StoryPart]:
        """脚注 / 尾注部件：各条脚注尾注的段落装进同一个故事部件（分隔符脚注不算）。"""
        parts: list[StoryPart] = []
        for story_name, suffix, tag in (
            ("footnote", REL_FOOTNOTES, W_FOOTNOTE),
            ("endnote", REL_ENDNOTES, W_ENDNOTE),
        ):
            part, root = self._linked(doc_rels, suffix)
            if root is None:
                continue
            state = StoryState(story_name, part, self._rels_for(part), [])
            objects_before, tables_before = len(self.objects), len(self.tables)
            for note in root:
                if note.tag == tag and (note.get(W_TYPE) or "") not in ("separator", "continuationSeparator"):
                    self._walk_blocks(note, story=state, table=None, cell=None, block_revision=None)
            parts.append(StoryPart(
                part=part, story=story_name, paragraphs=tuple(state.paragraphs),
                object_count=len(self.objects) - objects_before, table_count=len(self.tables) - tables_before))
        return parts

    def _build_comments(self, doc_rels: RelationshipSet) -> Comments:
        """批注部件：每条批注的文字 + 它在文档里的锚点（锚点在走段落时已收集）。"""
        part, root = self._linked(doc_rels, REL_COMMENTS)
        if root is None:
            return Comments()
        items: list[Comment] = []
        for comment_el in root:
            if comment_el.tag != W_COMMENT:
                continue
            comment_id = to_int(comment_el.get(W_ID))
            if comment_id is None:
                continue
            state = StoryState("comment", part, self._rels_for(part), [])
            self._walk_blocks(comment_el, story=state, table=None, cell=None, block_revision=None)
            paragraphs = tuple(state.paragraphs)
            items.append(Comment(
                id=comment_id,
                author=comment_el.get(w("author")),
                initials=comment_el.get(w("initials")),
                date=comment_el.get(w("date")),
                text="\n".join(p.text for p in paragraphs),
                paragraphs=paragraphs,
                anchors=tuple(self.comment_anchors.get(comment_id, ())),
            ))
        return Comments(present=True, part=part, items=tuple(items))

    # -- 背景 / warnings --------------------------------------------------------------------

    def _background(self, root: Any, doc_rels: RelationshipSet) -> Optional[Background]:
        """文档背景（w:background，在 w:body 之前）：页面底色或背景图。"""
        bg = first_child(root, W_BACKGROUND)
        if bg is None:
            return None
        raw = (bg.get(w("color")) or "").strip()
        color = Color(
            rgb=None if raw.lower() == "auto" else hex_color(raw),
            auto=raw.lower() == "auto",
            theme_color=(bg.get(w("themeColor")) or None),
            theme_shade=(bg.get(w("themeShade")) or None),
            theme_tint=(bg.get(w("themeTint")) or None),
        )
        image_part = None
        fill = next(bg.iter(qn(NS_V, "fill")), None)
        if fill is not None:
            relation = doc_rels.get(fill.get(_R_ID) or fill.get(_O_RELID))
            image_part = relation.resolved if relation is not None else None
        return Background(
            color=self.formats.finish_color(color),
            theme_color=bg.get(w("themeColor")) or None,
            image_part=image_part,
            display_background_shape=self._settings.display_background_shape,
        )

    def _final_warnings(self, comments: Comments) -> list[str]:
        self._counts["hyperlink_no_target"] = sum(
            1 for hl in self.hyperlinks if hl.target is None and hl.anchor is None)
        result = list(self.warnings)
        for key, template in _NOTES.items():
            count = self._counts.get(key, 0)
            if count:
                result.append(template % count)
        missing = sorted(set(self.comment_anchors) - {comment.id for comment in comments.items})
        if missing:
            result.append(
                "有 %d 条批注只在正文里有锚点、批注部件里没有对应内容（批注 id：%s）"
                % (len(missing), "、".join(str(item) for item in missing[:20])))
        # 未识别的元素：装载器自己记的 + 格式解析器在 w:rPr / w:pPr / 样式 / 编号级别里记的，合起来按次数汇总
        unknown = dict(self._unknown)
        for tag, count in self.formats.unknown.items():
            unknown[tag] = unknown.get(tag, 0) + count
        for tag, count in sorted(unknown.items(), key=lambda item: (-item[1], item[0])):
            result.append("未识别或不支持的元素 %s（%d 处）已跳过" % (display_tag(tag), count))
        return result


# ---------------------------------------------------------------------------
# 模块级小工具
# ---------------------------------------------------------------------------


def _doc_defaults(styles_root: Any) -> tuple[Any, Any]:
    """w:docDefaults 里的 ``(w:rPr, w:pPr)``；没有为 (None, None)。"""
    if styles_root is None:
        return None, None
    defaults = first_child(styles_root, W_DOCDEFAULTS)
    if defaults is None:
        return None, None
    return (
        first_child(first_child(defaults, W_RPRDEFAULT), W_RPR),
        first_child(first_child(defaults, W_PPRDEFAULT), W_PPR),
    )


def _east_asian_lang(settings: Any, styles: StyleTable, defaults_rpr: Any) -> Optional[str]:
    """文档的东亚语言：设置里的 themeFontLang → 默认段落样式的 w:lang → 文档默认值的 w:lang。"""
    if settings.theme_font_lang is not None and settings.theme_font_lang.east_asia:
        return settings.theme_font_lang.east_asia
    default_style = styles.get(styles.default_paragraph_id)
    for rpr in (default_style.rpr if default_style is not None else None, defaults_rpr):
        lang = first_child(rpr, w("lang")) if rpr is not None else None
        if lang is not None and lang.get(w("eastAsia")):
            return lang.get(w("eastAsia"))
    return None


def _scheme_to_theme(name: str) -> str:
    lowered = name.strip().lower()
    return _SCHEME_ALIASES.get(lowered, lowered)


def _looks_like_watermark(obj: DrawingObject) -> bool:
    """页眉里像水印的形状：名称 / 替代文字带 Watermark 或「水印」，或是页面级定位的艺术字 / 文字框。"""
    if obj.story != "header":
        return False
    for text in (obj.name, obj.descr):
        if text and _WATERMARK_NAME.search(text):
            return True
    if obj.kind == "word_art":
        return True
    if obj.geometry and "t136" in obj.geometry.lower():  # VML 的 WordArt 水印形状类型
        return True
    anchor = obj.anchor
    page_relative = anchor is not None and (
        anchor.horizontal_relative == "page" or anchor.vertical_relative == "page")
    if obj.textbox_text and page_relative and (obj.kind == "text_box" or obj.rotation_deg not in (None, 0)):
        return True
    return False


def _summarize_revisions(items: list[Revision]) -> Revisions:
    counts: dict[str, int] = {}
    indexes: dict[str, set[int]] = {}
    for revision in items:
        counts[revision.kind] = counts.get(revision.kind, 0) + 1
        if revision.paragraph_index is not None:
            indexes.setdefault(revision.kind, set()).add(revision.paragraph_index)
    return Revisions(
        items=tuple(items), counts=counts,
        paragraph_indexes={kind: tuple(sorted(values)) for kind, values in indexes.items()},
    )


__all__ = ["Loader", "StoryState", "load_docx"]
