"""检查引擎（services/blind_check_engine）单测用的样本构造工具（纯内存拼 XML，不连库、不联网）。

复用任务 03 的 ``blind_check_docx_fixtures``（手拼 OOXML 包）。这里的 ``sample()`` 拼一份「有可靠结构」的文档：
默认段落样式 + 文档默认值（宋体 / 四号 / 固定值 25 磅）+ 标题 1 / 标题 2 样式（带大纲级别）+ 页眉页脚 + 节属性，
想测什么就往 ``body`` 里放什么段落、或改哪一块。
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional
from types import SimpleNamespace

from backend.services.blind_check_docx import DocxDocument, classify_document
from backend.services.blind_check_docx.classify import ClassificationResults
from backend.services.blind_check_docx.loader import load_docx
from backend.services.blind_check_engine.runner import EvaluatedItem, evaluate_item
from backend.tests import blind_check_docx_fixtures as fx

LONG = "本项目位于西安市高新区，招标范围为信息化系统建设，包括需求调研、软件开发、系统集成与运行维护，工期十二个月。"

#: 文档默认值：西文 Times New Roman、东亚宋体、四号（28 半磅）、行距固定值 25 磅
DEFAULTS = (
    "<w:docDefaults><w:rPrDefault><w:rPr>"
    '<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体" w:cs="Times New Roman"/>'
    '<w:sz w:val="28"/><w:szCs w:val="28"/>'
    "</w:rPr></w:rPrDefault><w:pPrDefault><w:pPr>"
    '<w:spacing w:after="0" w:line="500" w:lineRule="exact"/>'
    "</w:pPr></w:pPrDefault></w:docDefaults>"
)

#: 东亚字体走主题（minorEastAsia）的文档默认值——没有主题部件时解析不出来
THEME_DEFAULTS = (
    "<w:docDefaults><w:rPrDefault><w:rPr>"
    '<w:rFonts w:asciiTheme="minorHAnsi" w:eastAsiaTheme="minorEastAsia" w:hAnsiTheme="minorHAnsi"/>'
    '<w:sz w:val="28"/><w:szCs w:val="28"/>'
    "</w:rPr></w:rPrDefault><w:pPrDefault><w:pPr>"
    '<w:spacing w:after="0" w:line="500" w:lineRule="exact"/>'
    "</w:pPr></w:pPrDefault></w:docDefaults>"
)

FONT_SONG = '<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体"/>'
FONT_HEI = '<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="黑体"/>'
FONT_KAI = '<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="楷体"/>'
SIZE_28 = '<w:sz w:val="28"/><w:szCs w:val="28"/>'
SIZE_21 = '<w:sz w:val="21"/><w:szCs w:val="21"/>'
COLOR_RED = '<w:color w:val="FF0000"/>'
COLOR_AUTO = '<w:color w:val="auto"/>'
COLOR_BLACK = '<w:color w:val="000000"/>'
#: 段落格式：行距
LINE_EXACT_25 = '<w:spacing w:after="0" w:line="500" w:lineRule="exact"/>'
LINE_SINGLE = '<w:spacing w:after="0" w:line="240" w:lineRule="auto"/>'
LINE_1_5 = '<w:spacing w:after="0" w:line="360" w:lineRule="auto"/>'
LINE_AT_LEAST_20 = '<w:spacing w:after="0" w:line="400" w:lineRule="atLeast"/>'


def heading_style(level: int, *, run_props: str = "") -> str:
    """「标题 N」样式：带大纲级别；``run_props`` 是它的字符格式（w:rPr 的内容）。"""
    rpr = "<w:rPr>%s</w:rPr>" % run_props if run_props else ""
    return (
        '<w:style w:type="paragraph" w:styleId="Heading%d"><w:name w:val="heading %d"/><w:basedOn w:val="Normal"/>'
        '<w:qFormat/><w:pPr><w:outlineLvl w:val="%d"/></w:pPr>%s</w:style>' % (level, level, level - 1, rpr)
    )


#: 标题 1 黑体三号、标题 2 宋体四号
HEADING_STYLES = (
    heading_style(1, run_props=FONT_HEI + '<w:sz w:val="32"/><w:szCs w:val="32"/>')
    + heading_style(2, run_props=FONT_SONG + SIZE_28)
)

#: 2.5 厘米 = 1417 缇（Word 的存储值）；页眉 1.5 厘米、页脚 1.75 厘米
SECT_25 = fx.sect_pr(margins=(1417, 1417, 1417, 1417, 851, 992, 0))
#: 上 2.54 厘米（1440 缇 = 1 英寸）、其余 3.17 厘米（1800 缇）——Word 英文模板的缺省
SECT_WORD_DEFAULT = fx.sect_pr(margins=(1440, 1800, 1440, 1800, 851, 992, 0))


def sample(
    body: str = "",
    *,
    styles: str = HEADING_STYLES,
    doc_defaults: str = DEFAULTS,
    with_theme: bool = True,
    headers: Optional[dict] = None,
    footers: Optional[dict] = None,
    sect: str = SECT_25,
) -> fx.PackageBuilder:
    """拼一份文档：``body`` 是正文段落 XML，末尾放节属性 ``sect``（页眉页脚引用写在它里面）。

    ``headers`` / ``footers``：``{部件名: (关系 id, 部件内容)}``，如 ``{"header1.xml": ("rIdH1", fx.text_p("页眉文字"))}``。
    """
    builder = fx.PackageBuilder()
    builder.styles(styles, doc_defaults=doc_defaults)
    if with_theme:
        builder.theme()
    builder.document(body + sect)
    for name, (rel_id, content) in (headers or {}).items():
        builder.header(name, content, rel_id)
    for name, (rel_id, content) in (footers or {}).items():
        builder.footer(name, content, rel_id)
    return builder


def structured_body(*paragraphs: str, heading_count: int = 1) -> str:
    """一个标题 + 若干正文段落 + 收尾标题（让文档有可靠的结构，正文段落给高置信）。"""
    heads = "".join(fx.text_p("第%s章 总则" % "一二三四五"[n], '<w:pStyle w:val="Heading1"/>') for n in range(heading_count))
    tail = fx.text_p("第二章 附则", '<w:pStyle w:val="Heading2"/>')
    return heads + "".join(paragraphs) + tail


def load(builder: fx.PackageBuilder, tmp_path: Path, name: str = "doc.docx"):
    """存盘 → 文档模型 → 归类结果。"""
    document = load_docx(builder.save(tmp_path / name))
    return document, classify_document(document)


def item(group_key: str, item_key: str, value, *, raw: str = "示例要求", display: str = "", **overrides) -> SimpleNamespace:
    """一条检查项（与 CheckItem 同名字段）。"""
    values = {
        "group_key": group_key,
        "item_key": item_key,
        "group_label": {"body": "正文", "heading": "标题", "paragraph": "段落", "pagesetup": "页面设置"}.get(group_key, group_key),
        "label": item_key,
        "raw": raw,
        "value": value,
        "display": display or str(value),
        "level": "fatal",
        "level_source": "official",
        "enabled": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def judge(document: DocxDocument, results: ClassificationResults, check_item: SimpleNamespace) -> EvaluatedItem:
    """按一个检查项判一次（引擎的正式口径，含降级与 warnings）。"""
    return evaluate_item(document, results, check_item, warnings=document.warnings)


__all__ = [
    "COLOR_AUTO", "COLOR_BLACK", "COLOR_RED", "DEFAULTS", "FONT_HEI", "FONT_KAI", "FONT_SONG", "HEADING_STYLES", "LONG",
    "LINE_1_5", "LINE_AT_LEAST_20", "LINE_EXACT_25", "LINE_SINGLE", "SECT_25", "SECT_WORD_DEFAULT", "SIZE_21", "SIZE_28",
    "THEME_DEFAULTS", "fx", "heading_style", "item", "judge", "load", "sample", "structured_body",
]
