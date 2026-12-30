"""docx 文档模型 — 服务端 docx 合规检查的底座（任务 03，doc/workspace/49 §4.3）。

把一份 docx 一次性读成带位置的结构化模型，回答「某个字符、某段文字最终显示成什么格式」。
**只做读取与解析，不做任何合规判定**（段落归类是任务 04，检查项是 12–19）。

    from backend.services.blind_check_docx import load_docx

    document = load_docx(path)                 # DocxLoadError：打不开 / 不是 docx / XML 损坏
    if document.warnings:                      # 不空 = 模型有不完整之处，报告里要带出去
        ...
    paragraph = document.paragraph(12)         # 正文段序号，1 起，与 Word 正文故事一致
    for segment in build_segments(paragraph):  # 按有效格式切成的文字片段
        segment.run_props.fonts.eastAsia, segment.run_props.size, segment.run_props.bold

包结构（入口路径 ``backend.services.blind_check_docx``）：
- errors.py      DocxLoadError
- units.py       单位换算（twip / 半磅 / 八分之一磅 / EMU）
- xmlutil.py     命名空间、常用标签、XML 解析与取值小工具
- model.py       全部数据类（DocxDocument / Paragraph / TextRun / RunProps / ParaProps / Section / Table …）
- styles.py      样式表、w:rPr / w:pPr 解析、主题字体与颜色、有效格式解析器（含开关属性的翻转规则）
- numbering.py   编号定义（abstractNum / num / 级别覆盖），不计算显示的编号
- parts.py       包级部件：关系、内容类型、文档属性、设置、主题、媒体清单
- sections.py    节的页面设置（纸张、方向、页边距、页码、网格）
- tables.py      表格 / 行 / 格属性，表格样式条件格式的命中与合并
- drawings.py    图形对象（DrawingML / VML / OLE）
- paragraphs.py  段落装载（文字口径、域、超链接、批注锚点、修订）
- blocks.py      正文与表格的遍历（段序号在这里定）
- loader.py      load_docx：打开压缩包、校验、编排各部件
- segments.py    把段落切成有效格式一致的文字片段

约定：模型不可变（集合都是 tuple，只有 ``DocxDocument.warnings`` 是 list）；没写的属性保持 None，
不替用户补默认值；拿不准的 OOXML 行为在模块 docstring 与任务报告里单列。
"""

from __future__ import annotations

from backend.services.blind_check_docx.errors import DocxLoadError
from backend.services.blind_check_docx.loader import load_docx
from backend.services.blind_check_docx.model import (
    COLUMN_BREAK_CHAR,
    COMMENT_REFERENCE_CHAR,
    INLINE_OBJECT_CHAR,
    LINE_BREAK_CHAR,
    MAIN,
    MARKER_CHARS,
    NON_BREAKING_HYPHEN_CHAR,
    NOTE_REFERENCE_CHAR,
    PAGE_BREAK_CHAR,
    SOFT_HYPHEN_CHAR,
    TAB_CHAR,
    AnchorPosition,
    AppProperties,
    Background,
    Border,
    CellBorders,
    Color,
    Comment,
    CommentAnchor,
    Comments,
    CoreProperties,
    CustomProperty,
    DeletedText,
    DocDefaults,
    DocGrid,
    DocxDocument,
    DocumentProtection,
    DrawingObject,
    Field,
    Fonts,
    Frame,
    HeaderFooterRef,
    Hyperlink,
    MediaPart,
    ParaBorders,
    ParaProps,
    Paragraph,
    Revision,
    Revisions,
    RunBorders,
    RunProps,
    Section,
    Settings,
    Shading,
    ShapeFill,
    ShapeLine,
    Story,
    StoryPart,
    TabStop,
    Table,
    TableBorders,
    TableCell,
    TableFloating,
    TableLook,
    TableRow,
    TableWidth,
    TextBox,
    TextRun,
    Theme,
    ThemeFontLang,
    ThemeFonts,
)
from backend.services.blind_check_docx.numbering import AbstractNum, LevelOverride, Num, Numbering, NumberingLevel
from backend.services.blind_check_docx.segments import TextSegment, build_segments, iter_segments
from backend.services.blind_check_docx.sections import detect_paper
from backend.services.blind_check_docx.styles import FormatResolver, StyleDef, StyleTable
from backend.services.blind_check_docx.units import (
    eighth_points_to_pt,
    emu_to_cm,
    emu_to_pt,
    emu_to_twips,
    half_points_to_pt,
    line_multiple,
    pt_to_twips,
    twips_to_cm,
    twips_to_pt,
)
from backend.services.blind_check_docx.classify import ClassificationResults, classification_report, classify_document, heading_checks_available

__all__ = [
    # 入口
    "DocxLoadError",
    "load_docx",
    # 段落归类（任务 04）
    "ClassificationResults",
    "classification_report",
    "classify_document",
    "heading_checks_available",
    # 段落文字里的故事类型与记号字符
    "COLUMN_BREAK_CHAR",
    "COMMENT_REFERENCE_CHAR",
    "INLINE_OBJECT_CHAR",
    "LINE_BREAK_CHAR",
    "MAIN",
    "MARKER_CHARS",
    "NON_BREAKING_HYPHEN_CHAR",
    "NOTE_REFERENCE_CHAR",
    "PAGE_BREAK_CHAR",
    "SOFT_HYPHEN_CHAR",
    "TAB_CHAR",
    # 文档模型
    "AbstractNum",
    "AnchorPosition",
    "AppProperties",
    "Background",
    "Border",
    "CellBorders",
    "Color",
    "Comment",
    "CommentAnchor",
    "Comments",
    "CoreProperties",
    "CustomProperty",
    "DeletedText",
    "detect_paper",
    "DocDefaults",
    "DocGrid",
    "DocxDocument",
    "DocumentProtection",
    "DrawingObject",
    "Field",
    "Fonts",
    "FormatResolver",
    "Frame",
    "HeaderFooterRef",
    "Hyperlink",
    "LevelOverride",
    "MediaPart",
    "Num",
    "Numbering",
    "NumberingLevel",
    "ParaBorders",
    "ParaProps",
    "Paragraph",
    "Revision",
    "Revisions",
    "RunBorders",
    "RunProps",
    "Section",
    "Settings",
    "Shading",
    "ShapeFill",
    "ShapeLine",
    "Story",
    "StoryPart",
    "StyleDef",
    "StyleTable",
    "TabStop",
    "Table",
    "TableBorders",
    "TableCell",
    "TableFloating",
    "TableLook",
    "TableRow",
    "TableWidth",
    "TextBox",
    "TextRun",
    "TextSegment",
    "Theme",
    "ThemeFontLang",
    "ThemeFonts",
    # 片段
    "build_segments",
    "iter_segments",
    # 单位换算
    "eighth_points_to_pt",
    "emu_to_cm",
    "emu_to_pt",
    "emu_to_twips",
    "half_points_to_pt",
    "line_multiple",
    "pt_to_twips",
    "twips_to_cm",
    "twips_to_pt",
]
