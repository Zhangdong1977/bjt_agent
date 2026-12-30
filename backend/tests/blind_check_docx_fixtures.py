"""blind_check_docx 单元测试用的 docx 样本构造工具（纯内存拼 XML，不连任何外部服务）。

两种造法，按需要选：

1. **手拼包**（``PackageBuilder``）：不用 python-docx 的默认模板——它自带上百个样式、主题与设置，断言会被
   无关东西干扰。这里按 OOXML 的包结构直接拼 XML：内容类型、根关系、主文档、样式、编号、设置、主题、
   页眉页脚、批注都是手写的小片段，想测什么就放什么。格式解析、节 / 页眉页脚、修订、图形这些测试用它。
2. **python-docx 生成**（``Document()`` …）：要「像真实 Word 文件」的样本时用（默认模板里的主题与样式、
   python-docx 写出的批注 / 图片 / 分节），再需要往包里补部件时用 ``rewrite_zip`` / ``replace_in_zip`` 后处理。

所有文件都写到 pytest 的 ``tmp_path`` 下。
"""

from __future__ import annotations

import io
import random
import struct
import zipfile
import zlib
from pathlib import Path
from typing import Iterable, Mapping, Optional, Union
from xml.sax.saxutils import escape

# ---------------------------------------------------------------------------
# 常量：命名空间与内容类型
# ---------------------------------------------------------------------------

NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
NS_WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
NS_PIC = "http://schemas.openxmlformats.org/drawingml/2006/picture"
NS_V = "urn:schemas-microsoft-com:vml"
NS_O = "urn:schemas-microsoft-com:office:office"
NS_W10 = "urn:schemas-microsoft-com:office:word"
NS_WPS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
NS_WPG = "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup"
NS_W14 = "http://schemas.microsoft.com/office/word/2010/wordml"
NS_M = "http://schemas.openxmlformats.org/officeDocument/2006/math"
NS_W15 = "http://schemas.microsoft.com/office/word/2012/wordml"
NS_STRICT_W = "http://purl.oclc.org/ooxml/wordprocessingml/main"

NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
NS_CT = "http://schemas.openxmlformats.org/package/2006/content-types"
NS_OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_CORE_REL = "http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties"
NS_EXT_REL = "http://schemas.openxmlformats.org/package/2006/relationships/extended-properties"
NS_CUSTOM_REL = "http://schemas.openxmlformats.org/package/2006/relationships/custom-properties"

CT_DOCUMENT = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
CT_STYLES = "application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"
CT_NUMBERING = "application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"
CT_SETTINGS = "application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"
CT_THEME = "application/vnd.openxmlformats-officedocument.theme+xml"
CT_HEADER = "application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"
CT_FOOTER = "application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"
CT_COMMENTS = "application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"
CT_CORE = "application/vnd.openxmlformats-package.core-properties+xml"
CT_APP = "application/vnd.openxmlformats-officedocument.extended-properties+xml"
CT_CUSTOM = "application/vnd.openxmlformats-officedocument.custom-properties+xml"
CT_PNG = "image/png"
CT_RELS = "application/vnd.openxmlformats-package.relationships+xml"
CT_XML = "application/xml"

#: 根元素上的全部命名空间声明（w / r / mc / wp / a / pic / v / o / w10 / wps / wpg / w14 / m / w15）
NS_DECLS = " ".join(
    'xmlns:%s="%s"' % (prefix, uri)
    for prefix, uri in (
        ("w", NS_W), ("r", NS_R), ("mc", NS_MC), ("wp", NS_WP), ("a", NS_A), ("pic", NS_PIC), ("v", NS_V),
        ("o", NS_O), ("w10", NS_W10), ("wps", NS_WPS), ("wpg", NS_WPG), ("w14", NS_W14), ("m", NS_M),
        ("w15", NS_W15),
    )
)
W_DECLS = 'xmlns:w="%s" xmlns:r="%s"' % (NS_W, NS_R)

XML_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'

Data = Union[str, bytes]


def xml(body: str) -> str:
    """给一段 XML 加上声明。"""
    return XML_HEAD + body


def esc(text: str) -> str:
    """文字转义成 XML 文本。"""
    return escape(text)


# ---------------------------------------------------------------------------
# 正文片段：run / 段落 / 表格 / 节属性
# ---------------------------------------------------------------------------


def rpr(inner: str) -> str:
    """``w:rPr``；空串不输出。"""
    return "<w:rPr>%s</w:rPr>" % inner if inner else ""


def ppr(inner: str) -> str:
    """``w:pPr``；空串不输出。"""
    return "<w:pPr>%s</w:pPr>" % inner if inner else ""


def r(text: str, props: str = "") -> str:
    """一个只含文字的 ``w:r``：``r("甲乙", "<w:b/>")``。文字一律按 xml:space="preserve" 写。"""
    return '<w:r>%s<w:t xml:space="preserve">%s</w:t></w:r>' % (rpr(props), esc(text))


def run(children: str, props: str = "") -> str:
    """内容自定的 ``w:r``（制表符、换行、域代码、图形……）。"""
    return "<w:r>%s%s</w:r>" % (rpr(props), children)


def p(children: Union[str, Iterable[str]], props: str = "") -> str:
    """一个 ``w:p``：``p(r("甲"), '<w:jc w:val="center"/>')`` 或 ``p([r("甲"), r("乙")])``。"""
    body = children if isinstance(children, str) else "".join(children)
    return "<w:p>%s%s</w:p>" % (ppr(props), body)


def text_p(text: str, props: str = "") -> str:
    """只有一个纯文字 run 的段落；``props`` 是**段落**格式（w:pPr 的内容）。"""
    return p(r(text), props)


def text_run_p(text: str, run_props: str = "", para_props: str = "") -> str:
    """只有一个纯文字 run、并给这个 run 设了字符格式的段落：``text_run_p("甲", "<w:b/>", "<w:jc w:val=\\"both\\"/>")``。"""
    return p(r(text, run_props), para_props)


def tc(children: Union[str, Iterable[str]], tcpr: str = "") -> str:
    """一个 ``w:tc``。"""
    body = children if isinstance(children, str) else "".join(children)
    return "<w:tc><w:tcPr>%s</w:tcPr>%s</w:tc>" % (tcpr, body)


def tr(children: Union[str, Iterable[str]], trpr: str = "") -> str:
    """一个 ``w:tr``。"""
    body = children if isinstance(children, str) else "".join(children)
    return "<w:tr><w:trPr>%s</w:trPr>%s</w:tr>" % (trpr, body)


def table(rows: Iterable[str], tblpr: str = "", grid: Optional[Iterable[int]] = None) -> str:
    """一个 ``w:tbl``：``table([tr(tc(text_p("A1")) + tc(text_p("A2")))], '<w:tblW w:w="0" w:type="auto"/>', [4000, 4000])``。"""
    grid_xml = "".join('<w:gridCol w:w="%d"/>' % width for width in grid) if grid is not None else ""
    return "<w:tbl><w:tblPr>%s</w:tblPr><w:tblGrid>%s</w:tblGrid>%s</w:tbl>" % (tblpr, grid_xml, "".join(rows))


#: A4 纵向、常见页边距的节属性
SECT_A4 = (
    '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
    '<w:pgMar w:top="1440" w:right="1800" w:bottom="1440" w:left="1800" w:header="851" w:footer="992" w:gutter="0"/>'
    '<w:cols w:space="425"/><w:docGrid w:type="lines" w:linePitch="312"/></w:sectPr>'
)


def sect_pr(
    *,
    width: int = 11906,
    height: int = 16838,
    orient: Optional[str] = None,
    margins: tuple[int, int, int, int, int, int, int] = (1440, 1800, 1440, 1800, 851, 992, 0),
    headers: Optional[Mapping[str, str]] = None,
    footers: Optional[Mapping[str, str]] = None,
    title_pg: bool = False,
    break_type: Optional[str] = None,
    pg_num: str = "",
    extra: str = "",
) -> str:
    """拼一个 ``w:sectPr``。``margins`` 依次是上、右、下、左、页眉、页脚、装订线（twip）；
    ``headers`` / ``footers`` 是 ``{default|first|even: 关系 id}``。"""
    size = '<w:pgSz w:w="%d" w:h="%d"%s/>' % (width, height, ' w:orient="%s"' % orient if orient else "")
    top, right, bottom, left, header, footer, gutter = margins
    mar = (
        '<w:pgMar w:top="%d" w:right="%d" w:bottom="%d" w:left="%d" w:header="%d" w:footer="%d" w:gutter="%d"/>'
        % (top, right, bottom, left, header, footer, gutter)
    )
    refs = ""
    for tag, mapping in (("headerReference", headers), ("footerReference", footers)):
        for ref_type in ("default", "first", "even"):
            if mapping and ref_type in mapping:
                refs += '<w:%s w:type="%s" r:id="%s"/>' % (tag, ref_type, mapping[ref_type])
    return "<w:sectPr>%s%s%s%s%s%s%s%s</w:sectPr>" % (
        refs,
        '<w:type w:val="%s"/>' % break_type if break_type else "",
        size,
        mar,
        '<w:pgNumType %s/>' % pg_num if pg_num else "",
        "<w:titlePg/>" if title_pg else "",
        '<w:cols w:space="425"/><w:docGrid w:type="lines" w:linePitch="312"/>',
        extra,
    )


# ---------------------------------------------------------------------------
# 样式 / 编号 / 设置 / 主题 的缺省内容
# ---------------------------------------------------------------------------

#: 文档默认值：主题字体（正文）、小四、行距单倍
DOC_DEFAULTS = (
    "<w:docDefaults><w:rPrDefault><w:rPr>"
    '<w:rFonts w:asciiTheme="minorHAnsi" w:eastAsiaTheme="minorEastAsia" w:hAnsiTheme="minorHAnsi" w:cstheme="minorBidi"/>'
    '<w:sz w:val="24"/><w:szCs w:val="24"/>'
    '<w:lang w:val="en-US" w:eastAsia="zh-CN" w:bidi="ar-SA"/>'
    "</w:rPr></w:rPrDefault><w:pPrDefault><w:pPr>"
    '<w:spacing w:after="0" w:line="240" w:lineRule="auto"/>'
    "</w:pPr></w:pPrDefault></w:docDefaults>"
)

#: 没有任何文档默认值
EMPTY_DOC_DEFAULTS = "<w:docDefaults/>"

NORMAL_STYLE = (
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/>'
    '<w:rPr><w:lang w:val="en-US" w:eastAsia="zh-CN"/></w:rPr></w:style>'
)

#: 主题的字体方案：标题 majorFont = Calibri Light + 黑体（Hans）；正文 minorFont = Calibri + 宋体（Hans）；a:ea 留空
THEME_FONT_SCHEME = (
    '<a:fontScheme name="样本主题">'
    '<a:majorFont><a:latin typeface="Calibri Light"/><a:ea typeface=""/><a:cs typeface=""/>'
    '<a:font script="Jpan" typeface="ＭＳ ゴシック"/><a:font script="Hans" typeface="黑体"/></a:majorFont>'
    '<a:minorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/>'
    '<a:font script="Jpan" typeface="ＭＳ 明朝"/><a:font script="Hans" typeface="宋体"/></a:minorFont>'
    "</a:fontScheme>"
)

#: 只有西文字体、没有任何文种字体的主题（测「主题没给东亚字体」）
THEME_LATIN_ONLY = (
    '<a:fontScheme name="只有西文">'
    '<a:majorFont><a:latin typeface="Arial"/><a:ea typeface=""/><a:cs typeface=""/></a:majorFont>'
    '<a:minorFont><a:latin typeface="Times New Roman"/><a:ea typeface=""/><a:cs typeface=""/></a:minorFont>'
    "</a:fontScheme>"
)

#: a:ea 直接写了字体的主题
THEME_EA_FONT = (
    '<a:fontScheme name="EA 字体">'
    '<a:majorFont><a:latin typeface="Calibri Light"/><a:ea typeface="黑体"/><a:cs typeface=""/></a:majorFont>'
    '<a:minorFont><a:latin typeface="Calibri"/><a:ea typeface="楷体"/><a:cs typeface=""/></a:minorFont>'
    "</a:fontScheme>"
)

#: 主题配色（Office 默认配色）
THEME_COLOR_SCHEME = (
    '<a:clrScheme name="样本配色">'
    '<a:dk1><a:sysClr val="windowText" lastClr="000000"/></a:dk1>'
    '<a:lt1><a:sysClr val="window" lastClr="FFFFFF"/></a:lt1>'
    '<a:dk2><a:srgbClr val="44546A"/></a:dk2><a:lt2><a:srgbClr val="E7E6E6"/></a:lt2>'
    '<a:accent1><a:srgbClr val="4472C4"/></a:accent1>'
    '<a:accent2><a:srgbClr val="ED7D31"/></a:accent2>'
    '<a:accent3><a:srgbClr val="A5A5A5"/></a:accent3>'
    '<a:accent4><a:srgbClr val="FFC000"/></a:accent4>'
    '<a:accent5><a:srgbClr val="5B9BD5"/></a:accent5>'
    '<a:accent6><a:srgbClr val="70AD47"/></a:accent6>'
    '<a:hlink><a:srgbClr val="0563C1"/></a:hlink><a:folHlink><a:srgbClr val="954F72"/></a:folHlink>'
    "</a:clrScheme>"
)

DEFAULT_SETTINGS = (
    "<w:settings>"
    '<w:zoom w:percent="100"/>'
    '<w:themeFontLang w:val="en-US" w:eastAsia="zh-CN"/>'
    '<w:compat><w:compatSetting w:name="compatibilityMode" '
    'w:uri="http://schemas.microsoft.com/office/word" w:val="15"/><w:doNotExpandShiftReturn/></w:compat>'
    "</w:settings>"
)


def theme_xml(
    font_scheme: str = THEME_FONT_SCHEME,
    color_scheme: str = THEME_COLOR_SCHEME,
    name: str = "样本主题",
    extra_elements: str = "",
) -> str:
    """完整的 word/theme/theme1.xml 内容。"""
    return xml(
        '<a:theme xmlns:a="%s" name="%s"><a:themeElements>%s%s</a:themeElements>%s</a:theme>'
        % (NS_A, name, color_scheme, font_scheme, extra_elements)
    )


def styles_xml(extra_styles: str = "", doc_defaults: str = DOC_DEFAULTS, normal: str = NORMAL_STYLE) -> str:
    """完整的 word/styles.xml 内容：文档默认值 + 默认段落样式 Normal + 自定义样式。"""
    return xml("<w:styles %s>%s%s%s</w:styles>" % (W_DECLS, doc_defaults, normal, extra_styles))


# ---------------------------------------------------------------------------
# 手拼包
# ---------------------------------------------------------------------------


class PackageBuilder:
    """按 OOXML 包结构拼一个 docx（见模块说明）。链式调用，最后 ``save(path)``。

    内容类型：``part(name, data, content_type)`` 登记部件与它的 Override；``defaults`` 是按扩展名的 Default。
    关系：``relate(rel_id, 类型后缀, 目标)`` 登记主文档的关系（外部链接加 ``external=True``）。
    """

    def __init__(self) -> None:
        self.parts: dict[str, bytes] = {}
        self.overrides: dict[str, str] = {}
        self.defaults: dict[str, str] = {"rels": CT_RELS, "xml": CT_XML}
        self.doc_rels: list[tuple[str, str, str, bool]] = []  # (rId, 类型后缀, 目标, 是否外部)
        self.root_rels: list[tuple[str, str, str]] = [("rId1", NS_OFFICE_REL + "/officeDocument", "word/document.xml")]

    # -- 部件与关系 -------------------------------------------------------------------------

    def part(self, name: str, data: Data, content_type: Optional[str] = None) -> "PackageBuilder":
        self.parts[name] = data if isinstance(data, bytes) else data.encode("utf-8")
        if content_type:
            self.overrides["/" + name] = content_type
        return self

    def drop(self, name: str) -> "PackageBuilder":
        """删掉一个部件（内容类型与关系不动——用来造「缺部件」的坏包）。"""
        self.parts.pop(name, None)
        return self

    def relate(self, rel_id: str, type_suffix: str, target: str, *, external: bool = False) -> "PackageBuilder":
        self.doc_rels.append((rel_id, type_suffix, target, external))
        return self

    def document(self, body: str, *, with_body: bool = True, root: Optional[str] = None, preamble: str = "") -> "PackageBuilder":
        """主文档部件。``preamble`` 放在 w:body 之前（如 w:background）；``root`` 可换成别的根元素
        （造「不是 Word 文档」「Strict」的样本）。"""
        if root is not None:
            content = xml(root)
        elif with_body:
            content = xml("<w:document %s>%s<w:body>%s</w:body></w:document>" % (NS_DECLS, preamble, body))
        else:
            content = xml("<w:document %s>%s</w:document>" % (NS_DECLS, preamble))
        return self.part("word/document.xml", content, CT_DOCUMENT)

    def rels_for(self, part_name: str, *rels: tuple[str, str, str, bool]) -> "PackageBuilder":
        """某个部件自己的关系（页眉里的图片、超链接等）：``rels`` 是 (rId, 类型后缀, 目标, 是否外部)。"""
        folder, _, file_name = part_name.rpartition("/")
        lines = [XML_HEAD, '<Relationships xmlns="%s">' % NS_PKG_REL]
        for rel_id, suffix, target, external in rels:
            lines.append(
                '<Relationship Id="%s" Type="%s/%s" Target="%s"%s/>'
                % (rel_id, NS_OFFICE_REL, suffix, esc(target), ' TargetMode="External"' if external else "")
            )
        lines.append("</Relationships>")
        return self.part("%s_rels/%s.rels" % (folder + "/" if folder else "", file_name), "".join(lines), CT_RELS)

    def styles(
        self, extra_styles: str = "", *, doc_defaults: str = DOC_DEFAULTS, normal: str = NORMAL_STYLE, raw: Optional[str] = None
    ) -> "PackageBuilder":
        self.part("word/styles.xml", raw if raw is not None else styles_xml(extra_styles, doc_defaults, normal), CT_STYLES)
        return self.relate("rIdStyles", "styles", "styles.xml")

    def numbering(self, content: str) -> "PackageBuilder":
        self.part(
            "word/numbering.xml",
            xml("<w:numbering %s>%s</w:numbering>" % (W_DECLS, content)),
            CT_NUMBERING,
        )
        return self.relate("rIdNumbering", "numbering", "numbering.xml")

    def settings(self, inner: str = DEFAULT_SETTINGS, *, raw: Optional[str] = None) -> "PackageBuilder":
        content = raw if raw is not None else xml("<w:settings %s>%s</w:settings>" % (W_DECLS, inner))
        self.part("word/settings.xml", content, CT_SETTINGS)
        return self.relate("rIdSettings", "settings", "settings.xml")

    def theme(
        self,
        font_scheme: str = THEME_FONT_SCHEME,
        color_scheme: str = THEME_COLOR_SCHEME,
        *,
        name: str = "样本主题",
        part_name: str = "word/theme/theme1.xml",
        raw: Optional[str] = None,
    ) -> "PackageBuilder":
        self.part(part_name, raw if raw is not None else theme_xml(font_scheme, color_scheme, name), CT_THEME)
        return self.relate("rIdTheme", "theme", part_name[len("word/"):] if part_name.startswith("word/") else part_name)

    def header(self, file_name: str, body: str, rel_id: str, *, raw: Optional[str] = None) -> "PackageBuilder":
        """页眉部件：``file_name`` 如 "header1.xml"，``body`` 是 w:p / w:tbl 片段。"""
        content = raw if raw is not None else xml("<w:hdr %s>%s</w:hdr>" % (NS_DECLS, body))
        self.part("word/%s" % file_name, content, CT_HEADER)
        return self.relate(rel_id, "header", file_name)

    def footer(self, file_name: str, body: str, rel_id: str, *, raw: Optional[str] = None) -> "PackageBuilder":
        """页脚部件：``file_name`` 如 "footer1.xml"，``body`` 是 w:p / w:tbl 片段。"""
        content = raw if raw is not None else xml("<w:ftr %s>%s</w:ftr>" % (NS_DECLS, body))
        self.part("word/%s" % file_name, content, CT_FOOTER)
        return self.relate(rel_id, "footer", file_name)

    def comments(self, content: str) -> "PackageBuilder":
        self.part("word/comments.xml", xml("<w:comments %s>%s</w:comments>" % (W_DECLS, content)), CT_COMMENTS)
        return self.relate("rIdComments", "comments", "comments.xml")

    def core(self, inner: str) -> "PackageBuilder":
        self.part(
            "docProps/core.xml",
            xml(
                '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
                'xmlns:dcmitype="http://purl.org/dc/dcmitype/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
                "%s</cp:coreProperties>" % inner
            ),
            CT_CORE,
        )
        return self._root_part("rIdCore", NS_CORE_REL, "docProps/core.xml")

    def app(self, inner: str) -> "PackageBuilder":
        self.part(
            "docProps/app.xml",
            xml(
                '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
                'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">%s</Properties>' % inner
            ),
            CT_APP,
        )
        return self._root_part("rIdApp", NS_EXT_REL, "docProps/app.xml")

    def custom(self, inner: str) -> "PackageBuilder":
        self.part(
            "docProps/custom.xml",
            xml(
                '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" '
                'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">%s</Properties>' % inner
            ),
            CT_CUSTOM,
        )
        return self._root_part("rIdCustom", NS_CUSTOM_REL, "docProps/custom.xml")

    def _root_part(self, rel_id: str, type_uri: str, target: str) -> "PackageBuilder":
        self.root_rels.append((rel_id, type_uri, target))
        return self

    # -- 输出 -------------------------------------------------------------------------------

    def content_types_xml(self) -> str:
        lines = [XML_HEAD, '<Types xmlns="%s">' % NS_CT]
        for ext, content_type in sorted(self.defaults.items()):
            lines.append('<Default Extension="%s" ContentType="%s"/>' % (ext, content_type))
        for part in sorted(self.overrides):
            lines.append('<Override PartName="%s" ContentType="%s"/>' % (part, self.overrides[part]))
        lines.append("</Types>")
        return "".join(lines)

    def root_rels_xml(self) -> str:
        lines = [XML_HEAD, '<Relationships xmlns="%s">' % NS_PKG_REL]
        for rel_id, type_uri, target in self.root_rels:
            lines.append('<Relationship Id="%s" Type="%s" Target="%s"/>' % (rel_id, type_uri, target))
        lines.append("</Relationships>")
        return "".join(lines)

    def doc_rels_xml(self) -> str:
        lines = [XML_HEAD, '<Relationships xmlns="%s">' % NS_PKG_REL]
        for rel_id, suffix, target, external in self.doc_rels:
            lines.append(
                '<Relationship Id="%s" Type="%s/%s" Target="%s"%s/>'
                % (rel_id, NS_OFFICE_REL, suffix, esc(target), ' TargetMode="External"' if external else "")
            )
        lines.append("</Relationships>")
        return "".join(lines)

    def entries(self) -> dict[str, bytes]:
        """包里的全部条目（部件名 → 字节）。"""
        result = dict(self.parts)
        result["word/_rels/document.xml.rels"] = self.doc_rels_xml().encode("utf-8")
        result["_rels/.rels"] = self.root_rels_xml().encode("utf-8")
        result["[Content_Types].xml"] = self.content_types_xml().encode("utf-8")
        return result

    def save(self, path: Union[str, Path]) -> Path:
        """写成 zip（docx）。条目顺序：内容类型、根关系、主文档在最前。"""
        target = Path(path)
        entries = self.entries()
        order = ["[Content_Types].xml", "_rels/.rels", "word/document.xml", "word/_rels/document.xml.rels"]
        names = [name for name in order if name in entries] + sorted(set(entries) - set(order))
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            for name in names:
                archive.writestr(name, entries[name])
        return target


def zip_bytes(entries: Mapping[str, Data], *, compress: bool = True) -> bytes:
    """把若干条目打成一个 zip（字节）：造没有主文档的 zip、缺内容类型的包等。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data if isinstance(data, bytes) else data.encode("utf-8"))
    return buffer.getvalue()


def rewrite_zip(
    source: Union[str, Path],
    target: Union[str, Path],
    *,
    replace: Mapping[str, Data] = None,  # type: ignore[assignment]
    add: Mapping[str, Data] = None,  # type: ignore[assignment]
    drop: Iterable[str] = (),
) -> Path:
    """复制一个 docx 并改包：替换 / 新增 / 删除部件。内容类型与关系要改的话，把改好的 xml 一起传进来。"""
    with zipfile.ZipFile(source) as archive:
        entries = {info.filename: archive.read(info.filename) for info in archive.infolist()}
    for name in drop:
        entries.pop(name, None)
    for name, data in {**(replace or {}), **(add or {})}.items():
        entries[name] = data if isinstance(data, bytes) else data.encode("utf-8")
    target_path = Path(target)
    with zipfile.ZipFile(target_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return target_path


def replace_in_zip(source: Union[str, Path], target: Union[str, Path], name: str, *, old: str, new: str) -> Path:
    """复制一个 docx，并把某个 XML 部件里的 ``old`` 换成 ``new``（字符串后处理；找不到 ``old`` 抛断言）。"""
    with zipfile.ZipFile(source) as archive:
        entries = {info.filename: archive.read(info.filename) for info in archive.infolist()}
    text = entries[name].decode("utf-8")
    assert old in text, "部件 %s 里找不到要替换的片段：%r" % (name, old[:60])
    entries[name] = text.replace(old, new).encode("utf-8")
    target_path = Path(target)
    with zipfile.ZipFile(target_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for part_name, data in entries.items():
            archive.writestr(part_name, data)
    return target_path


# ---------------------------------------------------------------------------
# 图片与图形片段
# ---------------------------------------------------------------------------


def tiny_png(rgb: tuple[int, int, int] = (255, 0, 0)) -> bytes:
    """1×1 像素的 PNG（最小合法图片）。"""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00" + bytes(rgb)))
        + chunk(b"IEND", b"")
    )


PIC_URI = "http://schemas.openxmlformats.org/drawingml/2006/picture"
SHAPE_URI = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
GROUP_URI = "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup"


def _pic_xml(rel_id: str, cx: int, cy: int, name: str) -> str:
    return (
        "<pic:pic><pic:nvPicPr><pic:cNvPr id=\"0\" name=\"%s\"/><pic:cNvPicPr/></pic:nvPicPr>"
        '<pic:blipFill><a:blip r:embed="%s"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="%d" cy="%d"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic>' % (name, rel_id, cx, cy)
    )


def inline_picture(
    rel_id: str,
    *,
    name: str = "图片 1",
    descr: str = "",
    cx: int = 1828800,
    cy: int = 914400,
    docpr_id: int = 1,
) -> str:
    """行内图片（``wp:inline``）的 ``w:drawing`` 片段。"""
    return (
        "<w:drawing>"
        '<wp:inline distT="0" distB="0" distL="0" distR="0">'
        '<wp:extent cx="%d" cy="%d"/><wp:effectExtent l="0" t="0" r="0" b="0"/>'
        '<wp:docPr id="%d" name="%s" descr="%s"/>'
        '<wp:cNvGraphicFramePr><a:graphicFrameLocks xmlns:a="%s" noChangeAspect="1"/></wp:cNvGraphicFramePr>'
        '<a:graphic><a:graphicData uri="%s">%s</a:graphicData></a:graphic></wp:inline></w:drawing>'
        % (cx, cy, docpr_id, esc(name), esc(descr), NS_A, PIC_URI, _pic_xml(rel_id, cx, cy, "seal.png"))
    )


def anchored_picture(
    rel_id: str,
    *,
    wrap: str = "wrapNone",
    behind_doc: bool = True,
    name: str = "浮动图片",
    descr: str = "",
    cx: int = 914400,
    cy: int = 914400,
    h_relative: str = "page",
    v_relative: str = "page",
    docpr_id: int = 2,
) -> str:
    """浮动图片（``wp:anchor``）的 ``w:drawing`` 片段。``wrap`` 是 wp:wrap* 元素名。"""
    return (
        "<w:drawing>"
        '<wp:anchor distT="0" distB="0" distL="114300" distR="114300" simplePos="0" relativeHeight="251658240" '
        'behindDoc="%d" locked="0" layoutInCell="1" allowOverlap="1">'
        '<wp:simplePos x="0" y="0"/>'
        '<wp:positionH relativeFrom="%s"><wp:posOffset>1000000</wp:posOffset></wp:positionH>'
        '<wp:positionV relativeFrom="%s"><wp:posOffset>2000000</wp:posOffset></wp:positionV>'
        "<wp:%s/>"
        '<wp:extent cx="%d" cy="%d"/><wp:effectExtent l="0" t="0" r="0" b="0"/>'
        '<wp:docPr id="%d" name="%s" descr="%s"/>'
        '<wp:cNvGraphicFramePr><a:graphicFrameLocks xmlns:a="%s" noChangeAspect="1"/></wp:cNvGraphicFramePr>'
        '<a:graphic><a:graphicData uri="%s">%s</a:graphicData></a:graphic></wp:anchor></w:drawing>'
        % (
            1 if behind_doc else 0, h_relative, v_relative, wrap, cx, cy, docpr_id, esc(name), esc(descr), NS_A,
            PIC_URI, _pic_xml(rel_id, cx, cy, "seal.png"),
        )
    )


def shape_sp_pr(
    *,
    cx: int = 1000000,
    cy: int = 500000,
    geometry: str = "rect",
    line: str = '<a:ln w="25400"><a:solidFill><a:srgbClr val="FF0000"/></a:solidFill></a:ln>',
    fill: str = '<a:solidFill><a:srgbClr val="FFFF00"/></a:solidFill>',
) -> str:
    """形状的 ``wps:spPr``：位置尺寸 + 预设几何 + 轮廓 + 填充。"""
    return (
        "<wps:spPr>"
        '<a:xfrm><a:off x="0" y="0"/><a:ext cx="%d" cy="%d"/></a:xfrm>'
        '<a:prstGeom prst="%s"><a:avLst/></a:prstGeom>%s%s'
        "</wps:spPr>" % (cx, cy, geometry, line, fill)
    )


def _wsp_xml(name: str, descr: str, sp_pr: str, txbx_body: str, object_id: int) -> str:
    txbx = "<wps:txbx><w:txbxContent>%s</w:txbxContent></wps:txbx>" % txbx_body if txbx_body else ""
    return (
        '<wps:wsp><wps:cNvPr id="%d" name="%s" descr="%s"/><wps:cNvSpPr/>%s%s<wps:bodyPr rot="0" anchor="t"/></wps:wsp>'
        % (object_id, esc(name), esc(descr), sp_pr, txbx)
    )


def _graphic(uri: str, inner: str) -> str:
    return (
        '<a:graphic><a:graphicData uri="%s">%s</a:graphicData></a:graphic>' % (uri, inner)
    )


def inline_shape(
    *,
    name: str = "矩形",
    descr: str = "",
    text_box_body: str = "",
    sp_pr: Optional[str] = None,
    docpr_id: int = 3,
) -> str:
    """行内形状（``wps:wsp``，可带文本框）的 ``w:drawing`` 片段。"""
    return (
        "<w:drawing>"
        '<wp:inline distT="0" distB="0" distL="0" distR="0">'
        '<wp:extent cx="1000000" cy="500000"/><wp:effectExtent l="0" t="0" r="0" b="0"/>'
        '<wp:docPr id="%d" name="%s" descr="%s"/>'
        '<wp:cNvGraphicFramePr><a:graphicFrameLocks xmlns:a="%s" noChangeAspect="1"/></wp:cNvGraphicFramePr>'
        "%s</wp:inline></w:drawing>"
        % (
            docpr_id, esc(name), esc(descr), NS_A,
            _graphic(SHAPE_URI, _wsp_xml(name, descr, sp_pr if sp_pr is not None else shape_sp_pr(), text_box_body, docpr_id)),
        )
    )


def anchored_text_box(body: str, *, name: str = "文本框 1", descr: str = "", docpr_id: int = 4) -> str:
    """浮动文本框（``wp:anchor`` + ``wps:wsp`` + ``wps:txbx``）的 ``w:drawing`` 片段；``body`` 是框内的 w:p。"""
    sp_pr = (
        '<wps:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="2000000" cy="800000"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/><a:ln><a:noFill/></a:ln></wps:spPr>'
    )
    return _drawing(
        _graphic(SHAPE_URI, _wsp_xml(name, descr, sp_pr, body, docpr_id)),
        name=name, descr=descr, docpr_id=docpr_id, wrap="wrapSquare", cx=2000000, cy=800000,
    )


def anchored_shape(
    *,
    name: str = "矩形",
    descr: str = "",
    sp_pr: Optional[str] = None,
    wrap: str = "wrapSquare",
    behind_doc: bool = False,
    docpr_id: int = 6,
) -> str:
    """浮动形状（``wp:anchor`` + ``wps:wsp``，不带文本框）的 ``w:drawing`` 片段。"""
    return _drawing(
        _graphic(SHAPE_URI, _wsp_xml(name, descr, sp_pr if sp_pr is not None else shape_sp_pr(), "", docpr_id)),
        name=name, descr=descr, docpr_id=docpr_id, wrap=wrap, behind_doc=behind_doc,
    )


def _drawing(
    graphic: str, *, name: str, descr: str, docpr_id: int, wrap: Optional[str], behind_doc: bool = False,
    cx: int = 1000000, cy: int = 500000,
) -> str:
    """一个 DrawingML 对象的 ``w:drawing``：``wrap`` 为 None 是行内（wp:inline），否则是浮动（wp:anchor）。"""
    doc_pr = '<wp:docPr id="%d" name="%s"%s/>' % (docpr_id, esc(name), ' descr="%s"' % esc(descr) if descr else "")
    locks = '<wp:cNvGraphicFramePr><a:graphicFrameLocks xmlns:a="%s" noChangeAspect="1"/></wp:cNvGraphicFramePr>' % NS_A
    extent = '<wp:extent cx="%d" cy="%d"/><wp:effectExtent l="0" t="0" r="0" b="0"/>' % (cx, cy)
    if wrap is None:
        return "<w:drawing>" '<wp:inline distT="0" distB="0" distL="0" distR="0">' + extent + doc_pr + locks + graphic + "</wp:inline></w:drawing>"
    return (
        "<w:drawing>"
        '<wp:anchor distT="0" distB="0" distL="114300" distR="114300" simplePos="0" relativeHeight="251659264" '
        'behindDoc="%d" locked="0" layoutInCell="1" allowOverlap="1">'
        '<wp:simplePos x="0" y="0"/>'
        '<wp:positionH relativeFrom="column"><wp:posOffset>100000</wp:posOffset></wp:positionH>'
        '<wp:positionV relativeFrom="paragraph"><wp:posOffset>0</wp:posOffset></wp:positionV>'
        "<wp:%s/>" % (1 if behind_doc else 0, wrap)
        + extent + doc_pr + locks + graphic + "</wp:anchor></w:drawing>"
    )


def group_drawing(*, name: str = "组合 1", members: str, docpr_id: int = 5, wrap: str = "") -> str:
    """组合（``wpg:wgp``）的 ``w:drawing`` 片段；``members`` 是 wps:wsp / pic:pic 成员（见 group_member_*）。
    ``wrap`` 给了就是浮动组合（``wp:anchor`` + 该 wp:wrap* 元素），否则是行内组合。"""
    inner = (
        '<wpg:wgp><wpg:cNvPr id="%d" name="%s"/><wpg:cNvGrpSpPr/>'
        '<wpg:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="2000000" cy="1000000"/>'
        '<a:chOff x="0" y="0"/><a:chExt cx="2000000" cy="1000000"/></a:xfrm></wpg:grpSpPr>%s</wpg:wgp>'
        % (docpr_id, esc(name), members)
    )
    if wrap:
        container = (
            '<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" relativeHeight="1" behindDoc="0" '
            'locked="0" layoutInCell="1" allowOverlap="1"><wp:simplePos x="0" y="0"/>'
            '<wp:positionH relativeFrom="column"><wp:posOffset>0</wp:posOffset></wp:positionH>'
            '<wp:positionV relativeFrom="paragraph"><wp:posOffset>0</wp:posOffset></wp:positionV>'
            "<wp:%s/>" % wrap
        )
        closing = "</wp:anchor>"
    else:
        container = '<wp:inline distT="0" distB="0" distL="0" distR="0">'
        closing = "</wp:inline>"
    return (
        "<w:drawing>" + container
        + '<wp:extent cx="2000000" cy="1000000"/><wp:effectExtent l="0" t="0" r="0" b="0"/>'
        '<wp:docPr id="%d" name="%s"/>'
        '<wp:cNvGraphicFramePr><a:graphicFrameLocks xmlns:a="%s" noChangeAspect="1"/></wp:cNvGraphicFramePr>'
        "%s" % (docpr_id, esc(name), NS_A, _graphic(GROUP_URI, inner))
        + closing + "</w:drawing>"
    )


def group_member_shape(name: str = "成员形状", *, sp_pr: Optional[str] = None) -> str:
    """组合里的形状成员（``wps:wsp``），给 ``group_drawing(members=…)``。"""
    return _wsp_xml(name, "", sp_pr if sp_pr is not None else shape_sp_pr(), "", 20)


def group_member_picture(rel_id: str, *, cx: int = 500000, cy: int = 500000, name: str = "成员图片.png") -> str:
    """组合里的图片成员（``pic:pic``），给 ``group_drawing(members=…)``。"""
    return _pic_xml(rel_id, cx, cy, name)


def vml_text_box(body: str, *, shape_id: str = "文本框 1", style: str = "", extra_attrs: str = "") -> str:
    """VML 文本框（``w:pict`` + ``v:shape`` + ``v:textbox``）；``body`` 是框内的 w:p。"""
    return (
        '<w:pict><v:shape id="%s" o:spid="%s" type="#_x0000_t202" style="width:200pt;height:50pt;%s" %s>'
        '<v:textbox><w:txbxContent>%s</w:txbxContent></v:textbox></v:shape></w:pict>'
        % (shape_id, shape_id, style, extra_attrs, body)
    )


def vml_shape(shape_id: str, *, style: str = "width:100pt;height:50pt", attrs: str = 'type="#_x0000_t202"', inner: str = "") -> str:
    """VML 形状的 ``w:pict`` 片段（``attrs`` 是 v:shape 上的其余属性，默认是矩形类型）。"""
    return '<w:pict><v:shape id="%s" o:spid="%s" style="%s" %s>%s</v:shape></w:pict>' % (
        shape_id, shape_id, style, attrs, inner)


def field(instr: str, result: str, *, result_props: str = "") -> str:
    """复杂域的片段：``field(" PAGE ", "1")`` → fldChar begin / instrText / separate / 结果 / end。"""
    return (
        run('<w:fldChar w:fldCharType="begin"/>')
        + run("<w:instrText xml:space=\"preserve\">%s</w:instrText>" % esc(instr))
        + run('<w:fldChar w:fldCharType="separate"/>')
        + r(result, result_props)
        + run('<w:fldChar w:fldCharType="end"/>')
    )


def simple_field(instr: str, result: str) -> str:
    """简单域（``w:fldSimple``）的片段。"""
    return '<w:fldSimple w:instr="%s">%s</w:fldSimple>' % (esc(instr), r(result))


# ---------------------------------------------------------------------------
# 合成的大文档（性能探针用）
# ---------------------------------------------------------------------------

SYNTHETIC_STYLES = (
    '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/>'
    "<w:next w:val=\"Normal\"/><w:pPr><w:keepNext/><w:keepLines/><w:spacing w:before=\"240\" w:after=\"120\"/>"
    '<w:outlineLvl w:val="0"/></w:pPr>'
    '<w:rPr><w:rFonts w:asciiTheme="majorHAnsi" w:eastAsiaTheme="majorEastAsia" w:hAnsiTheme="majorHAnsi"/>'
    '<w:b/><w:bCs/><w:sz w:val="32"/><w:szCs w:val="32"/></w:rPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Body"><w:name w:val="正文缩进"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:jc w:val="both"/><w:ind w:firstLine="480"/>'
    '<w:spacing w:line="360" w:lineRule="auto" w:after="0"/></w:pPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="BulletItem"><w:name w:val="项目符号"/><w:basedOn w:val="Body"/>'
    '<w:pPr><w:numPr><w:numId w:val="1"/><w:ilvl w:val="0"/></w:numPr><w:ind w:left="720" w:firstLine="0"/></w:pPr>'
    "</w:style>"
    '<w:style w:type="paragraph" w:styleId="NumberItem"><w:name w:val="编号项"/><w:basedOn w:val="Body"/>'
    '<w:pPr><w:numPr><w:numId w:val="1"/><w:ilvl w:val="1"/></w:numPr></w:pPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="TableCell"><w:name w:val="表格文字"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr><w:rPr><w:sz w:val="21"/><w:szCs w:val="21"/></w:rPr>'
    "</w:style>"
    '<w:style w:type="table" w:styleId="GridTable"><w:name w:val="Grid Table"/>'
    '<w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr><w:rPr/>'
    "<w:tblPr><w:tblBorders>"
    + "".join(
        '<w:%s w:val="single" w:sz="4" w:space="0" w:color="auto"/>' % side
        for side in ("top", "left", "bottom", "right", "insideH", "insideV")
    )
    + "</w:tblBorders>"
    '<w:tblLook w:val="04A0" w:firstRow="1" w:lastRow="0" w:firstColumn="1" w:lastColumn="0" w:noHBand="0" w:noVBand="1"/>'
    "</w:tblPr>"
    '<w:tblStylePr w:val="firstRow"><w:rPr><w:b/></w:rPr></w:tblStylePr>'
    '<w:tblStylePr w:val="firstCol"><w:tcPr><w:shd w:val="clear" w:color="auto" w:fill="D9E2F3"/></w:tcPr></w:tblStylePr>'
    "</w:style>"
    '<w:style w:type="character" w:styleId="Strong"><w:name w:val="强调"/><w:rPr><w:b/><w:bCs/></w:rPr></w:style>'
    '<w:style w:type="character" w:styleId="Warning"><w:name w:val="警示"/>'
    '<w:rPr><w:color w:val="FF0000"/><w:u w:val="single"/></w:rPr></w:style>'
    '<w:style w:type="character" w:styleId="Tiny"><w:name w:val="小字"/><w:rPr><w:sz w:val="18"/></w:rPr></w:style>'
)

SYNTHETIC_NUMBERING = (
    '<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="hybridMultilevel"/>'
    '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="●"/><w:lvlJc w:val="left"/>'
    '<w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr>'
    '<w:rPr><w:rFonts w:ascii="Symbol" w:hAnsi="Symbol" w:hint="default"/></w:rPr></w:lvl>'
    '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2"/><w:lvlJc w:val="left"/>'
    '<w:pPr><w:ind w:left="1080" w:hanging="360"/></w:pPr></w:lvl>'
    '<w:lvl w:ilvl="2"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/><w:lvlText w:val="%3)"/><w:lvlJc w:val="left"/>'
    '<w:pPr><w:ind w:left="1440" w:hanging="360"/></w:pPr></w:lvl>'
    '</w:abstractNum><w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
)

_CJK_WORDS = (
    "投标文件", "技术方案", "项目实施", "质量保证", "售后服务", "工期安排", "组织架构", "人员配置", "设备清单",
    "安全文明", "应急预案", "培训计划", "验收标准", "合同条款", "公司简介", "业绩证明", "资格声明", "承诺书",
)
_FILLER = "本项目位于西安市高新区，招标范围为信息化系统建设，包括需求调研、软件开发、系统集成、部署上线与运行维护等工作内容，工期为十二个月。"


def synthetic_document(paragraph_count: int = 13_000, *, seed: int = 20261217) -> PackageBuilder:
    """约 ``paragraph_count`` 段的合成文档（含表格内段落）：6 种段落样式、表格样式、3 种字符样式、三级编号。

    混合格式：每段由 1～5 个 run 组成，run 交错带直接加粗 / 斜体 / 颜色 / 字号 / 字符样式 / 直接字体，
    每隔几段一个标题，另有项目符号段、编号段与 4×3 的表格。随机数用固定种子，文档内容每次一样。
    """
    rng = random.Random(seed)
    pieces: list[str] = []
    made = 0
    table_no = 0
    while made < paragraph_count:
        if made % 600 == 0:
            pieces.append(text_p("第 %d 章 技术方案" % (made // 600 + 1), '<w:pStyle w:val="Heading1"/>'))
            made += 1
        elif made % 137 == 0 and made + 12 <= paragraph_count:
            table_no += 1
            rows = []
            for row_no in range(4):
                rows.append(tr(
                    tc(text_p("表%d-行%d-列%d" % (table_no, row_no, col_no), '<w:pStyle w:val="TableCell"/>'))
                    for col_no in range(3)
                ))
            pieces.append(table(rows, '<w:tblStyle w:val="GridTable"/><w:tblW w:w="7800" w:type="dxa"/>', [2600, 2600, 2600]))
            made += 12
        else:
            style = "BulletItem" if made % 25 == 7 else "NumberItem" if made % 25 == 13 else "Body"
            runs = []
            for run_no in range(rng.randint(1, 5)):
                text = rng.choice(_CJK_WORDS) + _FILLER[: rng.randint(10, len(_FILLER))]
                props = []
                if rng.random() < 0.3:
                    props.append("<w:b/>")
                if rng.random() < 0.15:
                    props.append("<w:i/>")
                if rng.random() < 0.15:
                    props.append('<w:color w:val="%06X"/>' % rng.randint(0, 0xFFFFFF))
                if rng.random() < 0.2:
                    props.append('<w:sz w:val="%d"/>' % rng.choice((18, 21, 24, 28, 32)))
                if rng.random() < 0.1:
                    props.append('<w:rFonts w:eastAsia="楷体" w:hint="eastAsia"/>')
                if run_no and rng.random() < 0.2:
                    props.insert(0, '<w:rStyle w:val="%s"/>' % rng.choice(("Strong", "Warning", "Tiny")))
                if rng.random() < 0.1:
                    runs.append(run("<w:tab/>", "".join(props)))
                runs.append(r(text, "".join(props)))
            pieces.append(p(runs, '<w:pStyle w:val="%s"/>' % style))
            made += 1
    pieces.append(SECT_A4)
    builder = PackageBuilder()
    builder.styles(SYNTHETIC_STYLES).numbering(SYNTHETIC_NUMBERING).theme().document("".join(pieces))
    return builder


__all__ = [
    "CT_APP", "CT_COMMENTS", "CT_CORE", "CT_CUSTOM", "CT_DOCUMENT", "CT_FOOTER", "CT_HEADER", "CT_NUMBERING",
    "CT_PNG", "CT_SETTINGS", "CT_STYLES", "CT_THEME", "DOC_DEFAULTS", "EMPTY_DOC_DEFAULTS", "GROUP_URI",
    "NS_DECLS", "NS_OFFICE_REL", "NS_STRICT_W", "NS_W", "NORMAL_STYLE", "PIC_URI", "PackageBuilder", "SECT_A4",
    "SHAPE_URI", "SYNTHETIC_NUMBERING", "SYNTHETIC_STYLES", "THEME_COLOR_SCHEME", "THEME_EA_FONT", "THEME_FONT_SCHEME",
    "THEME_LATIN_ONLY", "anchored_picture", "anchored_shape", "anchored_text_box", "esc", "field", "group_drawing",
    "group_member_picture",
    "group_member_shape", "inline_picture", "inline_shape", "p", "ppr", "r", "replace_in_zip", "rewrite_zip", "rpr",
    "run", "sect_pr", "shape_sp_pr", "simple_field", "styles_xml", "synthetic_document", "table", "tc", "text_p",
    "text_run_p", "theme_xml", "tiny_png", "tr", "vml_shape", "vml_text_box", "xml", "zip_bytes",
]
