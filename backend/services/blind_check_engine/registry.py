"""检查函数的登记表：哪个 (分组, 检测项) 由哪个函数判、依赖哪一类段落归类、受哪些文档模型 warnings 影响。

首批 8 项（key 以 ``docs/blind_check_rules/_catalog_reference.md`` 为准）：

- 正文：``font_names`` 正文字体、``size_half_points`` 正文字号、``standard_black`` 正文须为纯黑
  （``no_color`` 不允许正文彩色与它同一条判定）
- 标题：``font_names`` 标题通用字体、``size_half_points`` 标题通用字号
- 段落：``line_spacing`` 行距
- 页面设置：``margin_top_cm`` / ``margin_bottom_cm`` / ``margin_left_cm`` / ``margin_right_cm`` 页边距、
  ``no_header_footer`` 不允许插入页眉页脚

不在表里的检测项一律落「暂不支持」，不得判通过。以后加检查项只在这里登记：给函数 + 依赖的归类类别
（``body`` / ``heading`` / 其它见 ``blind_check_docx.classify`` 的 ``checks_available``；不依赖归类写 None）
+ 受影响的 warnings 关键字。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from backend.services.blind_check_docx.classify import ClassificationResults
from backend.services.blind_check_docx.model import DocxDocument

from backend.services.blind_check_engine.checks_page import (
    check_margin_bottom,
    check_margin_left,
    check_margin_right,
    check_margin_top,
    check_no_header_footer,
)
from backend.services.blind_check_engine.checks_text import (
    check_body_color,
    check_body_font,
    check_body_size,
    check_heading_font,
    check_heading_size,
    check_line_spacing,
)

# 任务 13：段落与排版（checks_para）。按模块引用，避免与其它任务同名函数的导入冲突
from backend.services.blind_check_engine import checks_para as _para
from backend.services.blind_check_engine import checks_glyph as _glyph
from backend.services.blind_check_engine import checks_heading as _heading
from backend.services.blind_check_engine import checks_table as _table
from backend.services.blind_check_engine import checks_page as _page
from backend.services.blind_check_engine import checks_traces as _traces
from backend.services.blind_check_engine import checks_numbering as _numbering
from backend.services.blind_check_engine import checks_identity as _identity
from backend.services.blind_check_engine.types import CheckResult

#: 检查函数的签名：纯函数，输入文档模型 + 归类结果 + 要求的机器值
CheckFunc = Callable[[DocxDocument, ClassificationResults, Any], CheckResult]
#: 需要模型研判的检查函数的签名：协程，输入文档模型 + 归类结果 + 要求的机器值 + 上下文
#: （``runner.ModelContext``：取消信号、同一方案的全部检查项、任务 id），返回 ``CheckResult``。
#: 登记在 ``CheckSpec.model_func`` 上；``runner.run_scheme_check`` 对这类项走 ``evaluate_model_item``。
ModelCheckFunc = Callable[[DocxDocument, ClassificationResults, Any, Any], Any]

# 文档模型 warnings 里含这些字样的，会影响相应检查项的判定（没有查出违规时转需人工确认）
_STYLELESS = "没有样式部件"  # 文档连 styles.xml 都没有：格式只能按直接格式解析，没查出违规也不判通过
_TEXT_WARNINGS: tuple[str, ...] = ("altChunk", _STYLELESS)  # altChunk = 外部引入的内容块没读进来
_SPACING_WARNINGS: tuple[str, ...] = ("altChunk", "编号定义", _STYLELESS)  # 编号级别也能带段落格式（行距）
# 正文颜色：实色文字填充（w14:textFill / w14:solidFill）文档模型已经解析、按「填充优先于 w:color」取色。
# 算不出颜色的填充（渐变 / 图案 / 无填充 / 主题色缺失）模型仍记成「未识别或不支持的元素 w14:xxx」：这时没查出违规也不判通过
_COLOR_WARNINGS: tuple[str, ...] = _TEXT_WARNINGS + ("w14:textFill", "w14:solidFill", "w14:gradFill", "w14:noFill",
                                                     "w14:patFill", "w14:blipFill", "w14:grpFill")
_SECTION_WARNINGS: tuple[str, ...] = ("节属性",)  # 末尾没有 w:sectPr，最后一节按缺省页面设置
_HEADER_WARNINGS: tuple[str, ...] = ("引用指向的部件不存在",)  # 页眉 / 页脚引用指向的部件缺失，按空处理


@dataclass(frozen=True)
class CheckSpec:
    """一个检测项的检查函数与它的依赖。"""

    func: CheckFunc
    # 依赖的段落类别；``checks_available`` 给出说明文字时这一项降级
    category: Optional[str] = None
    # ``DocxDocument.warnings`` 里含这些字样时影响判定
    warnings: tuple[str, ...] = ()
    # 需要模型研判的检查项（语义类）：给一个协程，``run_scheme_check`` 对它走异步路径，不调 ``func``。
    # ``func`` 仍要给（同步调用方——例如单测里逐项调用——会得到它）：返回「需要模型研判，未执行」的 ``unsupported``
    model_func: Optional[ModelCheckFunc] = None


def needs_model(document: DocxDocument, results: ClassificationResults, value: Any) -> CheckResult:
    """模型检查项的占位同步函数：这项要靠模型研判，同步路径不执行，落「暂不支持」而不是通过。"""
    return CheckResult(unsupported="本项需要模型研判，未执行", actual_summary="未执行")


CHECKS: dict[tuple[str, str], CheckSpec] = {
    ("body", "font_names"): CheckSpec(check_body_font, "body", _TEXT_WARNINGS),
    ("body", "size_half_points"): CheckSpec(check_body_size, "body", _TEXT_WARNINGS),
    ("body", "standard_black"): CheckSpec(check_body_color, "body", _COLOR_WARNINGS),
    ("body", "no_color"): CheckSpec(check_body_color, "body", _COLOR_WARNINGS),
    ("heading", "font_names"): CheckSpec(check_heading_font, "heading", _TEXT_WARNINGS),
    ("heading", "size_half_points"): CheckSpec(check_heading_size, "heading", _TEXT_WARNINGS),
    ("paragraph", "line_spacing"): CheckSpec(check_line_spacing, "body", _SPACING_WARNINGS),
    ("pagesetup", "margin_top_cm"): CheckSpec(check_margin_top, None, _SECTION_WARNINGS),
    ("pagesetup", "margin_bottom_cm"): CheckSpec(check_margin_bottom, None, _SECTION_WARNINGS),
    ("pagesetup", "margin_left_cm"): CheckSpec(check_margin_left, None, _SECTION_WARNINGS),
    ("pagesetup", "margin_right_cm"): CheckSpec(check_margin_right, None, _SECTION_WARNINGS),
    ("pagesetup", "no_header_footer"): CheckSpec(check_no_header_footer, None, _HEADER_WARNINGS),
}

# 任务 13：段落与排版 20 项。正文 / 段落组的格式项按正文段判（category="body"）；分页符、空行、目录有无看正文故事
# 的全部段落（不依赖归类，category=None）；题注、目录行距依赖各自的归类。段落格式项受编号定义影响（编号级别也能带
# 段落格式），沿用 _SPACING_WARNINGS。
CHECKS.update({
    ("body", "align"): CheckSpec(_para.check_body_align, "body", _SPACING_WARNINGS),
    ("body", "first_line_indent_chars"): CheckSpec(_para.check_body_first_line_indent, "body", _SPACING_WARNINGS),
    ("body", "no_spaces"): CheckSpec(_para.check_body_no_spaces, "body", _TEXT_WARNINGS),
    ("body", "no_empty_lines"): CheckSpec(_para.check_body_no_empty_lines, None, _TEXT_WARNINGS),
    ("body", "no_para_spacing"): CheckSpec(_para.check_body_no_para_spacing, "body", _SPACING_WARNINGS),
    ("body", "text_direction"): CheckSpec(_para.check_body_text_direction, "body", _SPACING_WARNINGS),
    ("paragraph", "no_para_spacing"): CheckSpec(_para.check_para_no_para_spacing, "body", _SPACING_WARNINGS),
    ("paragraph", "no_empty_lines"): CheckSpec(_para.check_para_no_empty_lines, None, _TEXT_WARNINGS),
    ("paragraph", "snap_to_grid"): CheckSpec(_para.check_snap_to_grid, "body", _SPACING_WARNINGS),
    ("paragraph", "indent_left_cm"): CheckSpec(_para.check_indent_left, "body", _SPACING_WARNINGS),
    ("paragraph", "indent_right_cm"): CheckSpec(_para.check_indent_right, "body", _SPACING_WARNINGS),
    ("paragraph", "no_indent"): CheckSpec(_para.check_no_indent, "body", _SPACING_WARNINGS),
    ("paragraph", "no_page_break"): CheckSpec(_para.check_no_page_break, None, _TEXT_WARNINGS),
    ("paragraph", "max_outline_level"): CheckSpec(_para.check_max_outline_level, None, _TEXT_WARNINGS),
    ("figure", "caption_align"): CheckSpec(_para.check_caption_align, "caption", _SPACING_WARNINGS),
    ("figure", "caption_indent_chars"): CheckSpec(_para.check_caption_indent, "caption", _SPACING_WARNINGS),
    ("figure", "caption_line_spacing"): CheckSpec(_para.check_caption_line_spacing, "caption", _SPACING_WARNINGS),
    ("toc", "no_toc"): CheckSpec(_para.check_no_toc, None, _TEXT_WARNINGS),
    ("toc", "require_toc"): CheckSpec(_para.check_require_toc, None, _TEXT_WARNINGS),
    ("toc", "toc_line_spacing_pt"): CheckSpec(_para.check_toc_line_spacing, "toc", _SPACING_WARNINGS),
})


#: 机器值为 False 也是一条要求的检测项——三态项：True = 必须、False = 不得、其余取值 = 继承 / 未设置
#: （「N 级标题加粗」：必须加粗 / 不得加粗 / 继承通用设置）。其余检测项的机器值为 False 一律表示
#: 「开关为否，本项不检查」（``runner.evaluate_item``）。以后新增三态项要登记在这里，否则取值为 False 的要求会被整条跳过
#: （2026-12-18 任务 11 发现：「三级标题不得加粗」被当成开关为否）。
FALSE_IS_REQUIREMENT: frozenset[tuple[str, str]] = frozenset(
    {("heading", "lv%d_must_bold" % level) for level in range(1, 8)}
)


# 任务 17：表格文字与边框 18 项（checks_table）。表格文字 / 表格属性项依赖「表格内文字」这一类有对象（category="table_text"，
# 文档没有表格时转需人工确认）；格式项受「没有样式部件」影响（样式带来的底纹、边框、对齐读不出来时没查出违规也不判通过）；
# 行距 / 首行缩进另受编号定义影响（编号级别也能带段落格式）。表格文字环绕、整行空白、表格截图是结构性判定，不依赖归类与样式。
# 参数型的三项（min_text_len / legacy_skip_font_size / textbox_as_figure）与图表字体、图表字号不依赖表格（没有表格时由检查函数
# 自己落「不适用」）。
_TABLE_FORMAT_WARNINGS: tuple[str, ...] = _TEXT_WARNINGS
CHECKS.update({
    ("figure", "font_names"): CheckSpec(_table.check_figure_font, None, _TEXT_WARNINGS),
    ("figure", "size_half_points"): CheckSpec(_table.check_figure_size, None, _TEXT_WARNINGS),
    ("figure", "table_font_check"): CheckSpec(_table.check_table_font_uniform, "table_text", _TEXT_WARNINGS),
    ("figure", "table_size_check"): CheckSpec(_table.check_table_size_uniform, "table_text", _TEXT_WARNINGS),
    ("figure", "tbl_text_align"): CheckSpec(_table.check_table_text_align, "table_text", _SPACING_WARNINGS),
    ("figure", "tbl_first_indent"): CheckSpec(_table.check_table_first_indent, "table_text", _SPACING_WARNINGS),
    ("figure", "tbl_line_spacing"): CheckSpec(_table.check_table_line_spacing, "table_text", _SPACING_WARNINGS),
    ("figure", "cell_valign"): CheckSpec(_table.check_cell_valign, "table_text", _TABLE_FORMAT_WARNINGS),
    ("figure", "no_cell_color"): CheckSpec(_table.check_no_cell_color, "table_text", _TABLE_FORMAT_WARNINGS),
    ("figure", "tbl_border_color"): CheckSpec(_table.check_table_border_color, "table_text", _TABLE_FORMAT_WARNINGS),
    ("figure", "tbl_line_width_pt"): CheckSpec(_table.check_table_line_width, "table_text", _TABLE_FORMAT_WARNINGS),
    ("figure", "tbl_border_style"): CheckSpec(_table.check_table_border_style, "table_text", _TABLE_FORMAT_WARNINGS),
    ("figure", "table_no_wrap"): CheckSpec(_table.check_table_no_wrap, "table_text", ()),
    ("figure", "no_empty_table_row"): CheckSpec(_table.check_no_empty_table_row, "table_text", ()),
    ("figure", "table_as_image"): CheckSpec(_table.check_table_as_image, None, ()),
    ("figure", "min_text_len"): CheckSpec(_table.check_min_text_len, None, ()),
    ("figure", "legacy_skip_font_size"): CheckSpec(_table.check_legacy_skip_font_size, None, ()),
    ("figure", "textbox_as_figure"): CheckSpec(_table.check_textbox_as_figure, None, ()),
})

# 任务 15：标题层级与分级格式 40 项（checks_heading）。标题通用对齐 / 缩进 / 行距与一至七级的字体 / 字号 / 对齐 / 缩进、级数、
# 大纲级别、每章另起一页、标题空格都按标题段判（category="heading"，没有可靠标题时转需人工确认）；格式项受「没有样式部件」
# 影响，对齐 / 缩进 / 行距另受编号定义影响。不得用 Word 标题样式（看正文流里的段落）与三个识别方式的开关不依赖归类。
# lv1–lv7_must_bold 的检查函数在任务 12 的 checks_glyph 里（三态项，见 FALSE_IS_REQUIREMENT），登记在这里。
CHECKS.update({
    ("heading", "align"): CheckSpec(_heading.check_heading_align, "heading", _SPACING_WARNINGS),
    ("heading", "indent_chars"): CheckSpec(_heading.check_heading_indent_chars, "heading", _SPACING_WARNINGS),
    ("heading", "line_spacing_pt"): CheckSpec(_heading.check_heading_line_spacing, "heading", _SPACING_WARNINGS),
    ("heading", "max_levels"): CheckSpec(_heading.check_heading_max_levels, "heading", _TEXT_WARNINGS),
    ("heading", "min_outline_levels"): CheckSpec(_heading.check_heading_min_outline_levels, "heading", _TEXT_WARNINGS),
    ("heading", "require_outline_level"): CheckSpec(_heading.check_heading_require_outline_level, "heading", _TEXT_WARNINGS),
    ("heading", "no_word_heading_style"): CheckSpec(_heading.check_heading_no_word_heading_style, None, _TEXT_WARNINGS),
    ("heading", "sub_levels_follow_body"): CheckSpec(_heading.check_heading_sub_levels_follow_body, None, ()),
    ("heading", "chapter_new_page"): CheckSpec(_heading.check_heading_chapter_new_page, "heading", _TEXT_WARNINGS),
    ("heading", "no_spaces"): CheckSpec(_heading.check_heading_no_spaces, "heading", _TEXT_WARNINGS),
    ("heading", "detect_by_style"): CheckSpec(_heading.check_heading_detect_by_style, None, ()),
    ("heading", "short_line_detect"): CheckSpec(_heading.check_heading_short_line_detect, None, _TEXT_WARNINGS),
})
CHECKS.update({
    key: CheckSpec(func, "heading", _SPACING_WARNINGS if key[1].endswith(("_align", "_indent_chars")) else _TEXT_WARNINGS)
    for key, func in _heading.LEVEL_CHECKS.items()
})
CHECKS.update({
    ("heading", "lv%d_must_bold" % level): CheckSpec(getattr(_glyph, "check_heading_lv%d_must_bold" % level), "heading", _TEXT_WARNINGS)
    for level in range(1, 8)
})

# 任务 12：字形与颜色 49 项（checks_glyph；lv1–lv7_must_bold 7 项见上面任务 15 的登记）。标题 / 正文项按各自的段落类别判
# （没有可靠对象时转需人工确认）；图表范围的字形项（表格内文字 + 文本框）与西文跟随中文字体不依赖单一类别，由检查函数在
# 没有表格与文本框时落「不适用」（category=None）；题注字体 / 字号依赖题注归类，目录各项依赖目录归类。格式项受「没有样式部件」
# 影响（样式带来的加粗、底纹读不出来时没查出违规也不判通过）；彩色 / 纯黑各项另受算不出的文字填充影响。严格区分仿宋是
# 字体比较方式的开关，检查函数只给出用量并落需人工确认，不看文档模型的 warnings。
_HEADING_GLYPH_KEYS = (
    "font_extra", "no_bold", "must_bold", "no_italic", "no_underline", "no_shading", "no_emphasis", "no_strike", "no_border",
    "char_spacing", "no_custom_char_spacing", "char_scale", "west_font_names", "check_west_font",
)
_BODY_GLYPH_KEYS = (
    "font_extra", "no_shading", "no_border", "no_emphasis", "no_strike", "char_scale", "char_spacing",
    "no_custom_char_spacing", "west_font_names", "check_west_font",
)
_FIGURE_GLYPH_KEYS = (
    "font_extra", "no_bold", "no_shading", "no_emphasis", "no_strike", "no_custom_char_spacing", "west_font_names", "check_west_font",
)
_TOC_GLYPH_KEYS = (
    "toc_font", "toc_size", "toc_no_underline", "toc_no_shading", "toc_no_bold", "toc_no_italic", "toc_no_strike", "toc_no_emphasis",
    "toc_no_custom_char_spacing",
)
CHECKS.update({
    ("heading", key): CheckSpec(getattr(_glyph, "check_heading_" + key), "heading", _TEXT_WARNINGS) for key in _HEADING_GLYPH_KEYS
})
CHECKS.update({
    ("heading", "no_color"): CheckSpec(_glyph.check_heading_no_color, "heading", _COLOR_WARNINGS),
    ("heading", "standard_black"): CheckSpec(_glyph.check_heading_standard_black, "heading", _COLOR_WARNINGS),
})
CHECKS.update({
    ("body", key): CheckSpec(getattr(_glyph, "check_body_" + key), "body", _TEXT_WARNINGS) for key in _BODY_GLYPH_KEYS
})
CHECKS.update({
    ("figure", key): CheckSpec(getattr(_glyph, "check_figure_" + key), None, _TEXT_WARNINGS) for key in _FIGURE_GLYPH_KEYS
})
CHECKS.update({
    ("figure", "no_color"): CheckSpec(_glyph.check_figure_no_color, None, _COLOR_WARNINGS),
    ("figure", "standard_black"): CheckSpec(_glyph.check_figure_standard_black, None, _COLOR_WARNINGS),
    ("figure", "caption_font_names"): CheckSpec(_glyph.check_figure_caption_font_names, "caption", _TEXT_WARNINGS),
    ("figure", "caption_size_half_points"): CheckSpec(_glyph.check_figure_caption_size_half_points, "caption", _TEXT_WARNINGS),
})
CHECKS.update({
    ("toc", key): CheckSpec(getattr(_glyph, "check_toc_" + key[len("toc_"):]), "toc", _TEXT_WARNINGS) for key in _TOC_GLYPH_KEYS
})
CHECKS.update({
    ("toc", "toc_no_color"): CheckSpec(_glyph.check_toc_no_color, "toc", _COLOR_WARNINGS),
    ("other", "strict_gb2312"): CheckSpec(_glyph.check_strict_gb2312, None, ()),
})

# 任务 14：页面设置扩展 18 项（checks_page）。节级项逐节判页面设置（不依赖归类），受「节属性」缺失影响；页码类看各节生效的
# 页眉 / 页脚部件里的 PAGE 域，页眉 / 页脚引用指向的部件缺失时没查出违规也不判通过；超链接受外部引入内容块与读不出指向的
# 链接影响；倒页受图形对象解析失败影响。每页固定行数 / 每行固定字数要分页信息，检查函数直接落需人工确认。
_PAGE_SECTION_WARNINGS: tuple[str, ...] = _SECTION_WARNINGS
_PAGE_NUMBER_WARNINGS: tuple[str, ...] = _HEADER_WARNINGS + _SECTION_WARNINGS
CHECKS.update({
    ("pagesetup", "orientation"): CheckSpec(_page.check_orientation, None, _PAGE_SECTION_WARNINGS),
    ("pagesetup", "paper"): CheckSpec(_page.check_paper, None, _PAGE_SECTION_WARNINGS),
    ("pagesetup", "margin_min_cm"): CheckSpec(_page.check_margin_min, None, _PAGE_SECTION_WARNINGS),
    ("pagesetup", "margin_max_cm"): CheckSpec(_page.check_margin_max, None, _PAGE_SECTION_WARNINGS),
    ("pagesetup", "gutter_cm"): CheckSpec(_page.check_gutter, None, _PAGE_SECTION_WARNINGS),
    ("pagesetup", "header_margin_cm"): CheckSpec(_page.check_header_margin, None, _PAGE_SECTION_WARNINGS),
    ("pagesetup", "footer_margin_cm"): CheckSpec(_page.check_footer_margin, None, _PAGE_SECTION_WARNINGS),
    ("pagesetup", "no_hyperlink"): CheckSpec(_page.check_no_hyperlink, None, ("altChunk", "超链接")),
    ("pagesetup", "no_page_color"): CheckSpec(_page.check_no_page_color, None, ()),
    ("pagesetup", "no_rotated_page"): CheckSpec(_page.check_no_rotated_page, None, ("图形对象解析失败",)),
    ("pagesetup", "page_num_arabic"): CheckSpec(_page.check_page_num_arabic, None, _PAGE_NUMBER_WARNINGS),
    ("pagesetup", "no_page_number"): CheckSpec(_page.check_no_page_number, None, _PAGE_NUMBER_WARNINGS),
    ("pagesetup", "page_num_align"): CheckSpec(_page.check_page_num_align, None, _PAGE_NUMBER_WARNINGS),
    ("pagesetup", "page_num_size"): CheckSpec(_page.check_page_num_size, None, _PAGE_NUMBER_WARNINGS),
    ("pagesetup", "page_num_font"): CheckSpec(_page.check_page_num_font, None, _PAGE_NUMBER_WARNINGS),
    ("pagesetup", "page_num_continuous"): CheckSpec(_page.check_page_num_continuous, None, _PAGE_NUMBER_WARNINGS),
    ("pagesetup", "lines_per_page"): CheckSpec(_page.check_lines_per_page, None, ()),
    ("pagesetup", "chars_per_line"): CheckSpec(_page.check_chars_per_line, None, ()),
})

# 任务 18：痕迹类 8 项（checks_traces）。都是开关项、不依赖段落归类（category=None）。零宽字符、修订、批注看全文的文字与标记，
# 受没读进来的内容影响（altChunk、子文档、未解析的实体、拼音注音）；水印 / 图片 / 电子签章看图形对象，图形对象解析失败或
# 页眉页脚部件缺失时没查出违规也不判通过。文档属性、编制软件读 docProps，不看文档模型的 warnings。
_TRACE_TEXT_WARNINGS: tuple[str, ...] = ("altChunk", "子文档引用", "实体引用", "拼音指南")
_TRACE_MARK_WARNINGS: tuple[str, ...] = ("altChunk", "子文档引用")
_TRACE_OBJECT_WARNINGS: tuple[str, ...] = ("altChunk", "子文档引用", "图形对象解析失败", "引用指向的部件不存在")
CHECKS.update({
    ("content", "no_zero_width"): CheckSpec(_traces.check_no_zero_width, None, _TRACE_TEXT_WARNINGS),
    ("content", "no_revisions"): CheckSpec(_traces.check_no_revisions, None, _TRACE_MARK_WARNINGS),
    ("content", "no_watermark"): CheckSpec(_traces.check_no_watermark, None, _TRACE_OBJECT_WARNINGS),
    ("content", "no_image"): CheckSpec(_traces.check_no_image, None, _TRACE_OBJECT_WARNINGS),
    ("content", "no_e_signature"): CheckSpec(_traces.check_no_e_signature, None, _TRACE_OBJECT_WARNINGS),
    ("content", "check_metadata"): CheckSpec(_traces.check_metadata, None, ()),
    ("other", "no_comments"): CheckSpec(_traces.check_no_comments, None, _TRACE_MARK_WARNINGS),
    ("other", "check_editor"): CheckSpec(_traces.check_editor, None, ()),
})

# 任务 16：标题编号 8 项（checks_numbering）。都按可靠标题判（category="heading"，没有可靠标题时转需人工确认）；自动编号的显示
# 文本靠编号定义推算，定义取不到时没查出违规也不判通过（「编号定义」）。标题序号规则是 9 选 1 的枚举（「不检测」落不适用），
# 其余 7 项是开关。
_NUMBERING_WARNINGS: tuple[str, ...] = ("altChunk", "编号定义")
CHECKS.update({
    ("heading", "number_style"): CheckSpec(_numbering.check_number_style, "heading", _NUMBERING_WARNINGS),
    ("heading", "check_attachment_number"): CheckSpec(_numbering.check_attachment_number, "heading", _NUMBERING_WARNINGS),
    ("heading", "require_number"): CheckSpec(_numbering.check_require_number, "heading", _NUMBERING_WARNINGS),
    ("heading", "check_number_format"): CheckSpec(_numbering.check_number_format, "heading", _NUMBERING_WARNINGS),
    ("heading", "check_number_sequence"): CheckSpec(_numbering.check_number_sequence, "heading", _NUMBERING_WARNINGS),
    ("heading", "no_auto_number"): CheckSpec(_numbering.check_no_auto_number, "heading", _NUMBERING_WARNINGS),
    ("heading", "no_level_jump"): CheckSpec(_numbering.check_no_level_jump, "heading", _NUMBERING_WARNINGS),
    ("heading", "restart_per_section"): CheckSpec(_numbering.check_restart_per_section, "heading", _NUMBERING_WARNINGS),
})

# 任务 19：投标人名称（语义）3 项（checks_identity）。不允许出现投标人名称、不允许汉字间夹带字母 / 符号暗号靠模型研判，
# 登记的是协程（``model_func``；同步路径落「暂不支持」，``run_scheme_check`` 走 ``evaluate_model_item``）；额外敏感关键词是
# 纯文字匹配（同步函数）。三项都是开关项（额外敏感关键词是关键词列表）、不依赖段落归类（category=None）；三项看的都是
# 全文文字，没读进来的内容块（altChunk、子文档引用、实体引用）会让「没有查出线索」转需人工确认。
_IDENTITY_TEXT_WARNINGS: tuple[str, ...] = ("altChunk", "子文档引用", "实体引用")
CHECKS.update({
    ("content", "no_bidder_name"): CheckSpec(needs_model, None, _IDENTITY_TEXT_WARNINGS, _identity.check_no_bidder_name),
    ("content", "no_cipher_mark"): CheckSpec(needs_model, None, _IDENTITY_TEXT_WARNINGS, _identity.check_no_cipher_mark),
    ("content", "extra_keywords"): CheckSpec(_identity.check_extra_keywords, None, _IDENTITY_TEXT_WARNINGS),
})


def check_spec(group_key: str, item_key: str) -> Optional[CheckSpec]:
    """按 (分组, 检测项) 取检查函数的登记；没登记返回 None（调用方落「暂不支持」）。"""
    return CHECKS.get((group_key, item_key))


def implemented_keys() -> tuple[tuple[str, str], ...]:
    """已实现的 (分组, 检测项)，按登记顺序。"""
    return tuple(CHECKS)


def affecting_warnings(spec: CheckSpec, warnings: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    """文档模型的 warnings 里会影响这一项判定的那些。"""
    if not warnings or not spec.warnings:
        return ()
    return tuple(message for message in warnings if any(keyword in message for keyword in spec.warnings))


__all__ = [
    "CHECKS",
    "FALSE_IS_REQUIREMENT",
    "CheckFunc",
    "CheckSpec",
    "ModelCheckFunc",
    "affecting_warnings",
    "check_spec",
    "implemented_keys",
    "needs_model",
]
