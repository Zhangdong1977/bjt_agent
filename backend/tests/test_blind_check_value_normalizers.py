"""暗标检查项「要求」取值的规范化（任务 02 / 34）：逐条规则的用例 + 官方方案库语料回归。

覆盖两件事：
  1. services/blind_check_values 的每条规则都有正反用例（开关 / 分级加粗 / 枚举 / 字号 / 字体 /
     关键词 / 行距 / 数值 / 缩进 / 「同正文」继承 / 空值 / 等级）；
  2. 官方方案库 rules_md（32 个省文件、108 条方案、2,243 个检查项）逐行过一遍：对得上目录的行取值必须
     规范化得了（规范化不了的必须在 value_gaps 里登记过），对不上目录的行必须在 unmapped_items 里
     登记过——各省 sources/<省>.json 的这两项就是登记簿。

纯单测：不连数据库 / Redis，不请求 conftest 的任何 fixture。检测项的取值定义取自仓库里的
检测项目录定义文件（docs/blind_check_rules/catalog/platform_rule_schema.json）。
"""

from __future__ import annotations

import json
from collections import Counter

import pytest

from backend.services.blind_check_catalog import (
    DEFAULT_RULES_MD_DIR,
    build_label_index,
    load_schema,
    resolve_item,
    schema_specs,
)
from backend.services.blind_check_rules_md import RuleTable, load_rules_markdown
from backend.services.blind_check_values import (
    CHINESE_SIZES,
    INHERIT_TARGETS,
    FieldSpec,
    NormalizedValue,
    normalize_level,
    normalize_requirement,
)

_SOURCES_DIR = DEFAULT_RULES_MD_DIR.parent / "sources"

# 语料规模护栏：官方方案库变了（加省、加方案、补采）要先重跑一遍，确认新增的行都走得通、登记全，再改这里
# （常数用 sales/.tmp/corpus_numbers.py 重取）。2026-12-23：按用户放在 docs/blind_check_rules/ 下的暗标编制规范
# 逐份重做后的库——15 省 24 条方案 794 行，行行对得上目录、取值行行能规范化（未导入 0 行、取值缺口 0 行）；
# 此前 2026-12-19 第二轮补采后是 32 省 108 条方案 2243 行。
CORPUS_PROVINCES = 15
# 每个有 sources JSON 的省都有 md
CORPUS_MD_PROVINCES = 15
CORPUS_SCHEMES = 24
CORPUS_INSTANCES = 794
# 检查项表不写「等级」列：官方方案的检查项不分等级，装载时一律按废标项计（2026-12-23 用户定的口径）；
# 库里再出现「未明确」「一般项」「关闭」这类等级就是写错了
CORPUS_LEVELS = {"": CORPUS_INSTANCES}
# 对不上目录的行、对上了目录但取值写法规范化不了的行：重做后的库里都是 0（检测项目录里没有对应检测项的要求不进表，写在各方案的录入说明里）
CORPUS_UNMAPPED_ROWS = 0
CORPUS_VALUE_GAPS = 0
# 没有「要求」留空的行：页数等要由招标文件填数值的要求，文件里没给数值的不进表
CORPUS_EMPTY_VALUES = {}
# 「标题序号规则」「全阿拉伯多级」选项的标签。检测项目录的旧数据把它误写成「三级“1.1.3、”」，
# 照抄标签的行因此对不上选项；目录副本已改正（docs/blind_check_rules/catalog/README.md）
ARABIC_NUMBER_STYLE = "全阿拉伯多级：一级“1.” 二级“1.1” 三级“1.1.1、”……以“、”或空格结尾"
ARABIC_LABEL_ROWS = {"贵州": 2}


@pytest.fixture(scope="module")
def specs() -> dict[tuple[str, str], FieldSpec]:
    return schema_specs(load_schema())


@pytest.fixture(scope="module")
def index() -> dict:
    return build_label_index(load_schema())


@pytest.fixture(scope="module")
def tables() -> list[RuleTable]:
    return load_rules_markdown(DEFAULT_RULES_MD_DIR)


@pytest.fixture(scope="module")
def sources() -> dict[str, dict]:
    """各省 sources/<省>.json（方案元数据 + 两本登记簿），省名作键。"""
    return {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in sorted(_SOURCES_DIR.glob("*.json"))}


def _norm(specs: dict, group_key: str, item_key: str, raw) -> object:
    return normalize_requirement(specs[(group_key, item_key)], raw)


def _outcome(result) -> tuple:
    """取可比对的四元组：是否解析成功、机器值、显示写法、继承目标。"""
    return (result.ok, result.value, result.display, result.inherit_from)


# ---------------------------------------------------------------------------
# 等级
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "expected"),
    [("废标项", "fatal"), ("一般项", "normal"), ("信息", "info"), ("关闭", "off"), (" 废标项。", "fatal"), ("FATAL", "fatal"), ("off", "off")],
)
def test_level_labels_map_to_level_codes(raw, expected):
    assert normalize_level(raw) == expected


@pytest.mark.unit
@pytest.mark.parametrize("raw", ["严重", "", None, "废标", "一般"])
def test_unknown_level_is_none(raw):
    assert normalize_level(raw) is None


# ---------------------------------------------------------------------------
# 开关项
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("raw", ["是", "开启", "启用", "TRUE", "True", "1", True, "须设置大纲级别", "禁止插入页眉页脚", "禁", "不得出现批注", "不允许设置页码", "该级必须加粗", "正文不得有彩色"])
def test_check_values_that_switch_the_prohibition_on(specs: dict, raw):
    assert _outcome(_norm(specs, "pagesetup", "no_header_footer", raw)) == (True, True, "是", None)


@pytest.mark.unit
@pytest.mark.parametrize("raw", ["否", "关闭", "不检", "不检测", "不检查", "FALSE", "0", False, "无", "禁用", "停用", "", None, "应该不检测"])
def test_check_values_that_switch_it_off(specs: dict, raw):
    assert _outcome(_norm(specs, "pagesetup", "no_header_footer", raw)) == (True, False, "否", None)


@pytest.mark.unit
@pytest.mark.parametrize("raw", ["不需要设置页码", "不要求目录", "无须设置页码", "无需目录", "maybe", "待定", "1.5"])
def test_check_value_that_cannot_be_judged_is_rejected_not_guessed(specs: dict, raw):
    result = _norm(specs, "pagesetup", "no_page_number", raw)
    assert not result.ok
    assert "无法判断开关取值" in result.error
    assert result.display == str(raw)


@pytest.mark.unit
def test_truly_empty_check_is_off_without_noise(specs: dict):
    assert _norm(specs, "body", "no_color", "") == _norm(specs, "body", "no_color", None)
    assert _outcome(_norm(specs, "body", "no_color", "")) == (True, False, "否", None)
    assert _norm(specs, "body", "no_color", "").warnings == []


@pytest.mark.unit
def test_check_written_as_empty_marker_is_off_and_says_so(specs: dict):
    result = _norm(specs, "body", "no_color", "（空）")
    assert _outcome(result) == (True, False, "否", None)
    assert result.warnings == ["要求为「(空)」，开关项按「否」处理"]


# ---------------------------------------------------------------------------
# 分级加粗（lvN_must_bold）
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("level", "raw", "expected"),
    [(1, "该级必须加粗", True), (2, "该级不得加粗", False), (7, "该级不得加粗", False), (1, "必须加粗", True), (1, "不加粗", False), (1, True, True), (1, False, False), (1, "是", True), (1, "否", False)],
)
def test_level_bold_reads_must_and_must_not(specs: dict, level: int, raw, expected: bool):
    display = "该级必须加粗" if expected else "该级不得加粗"
    assert _outcome(_norm(specs, "heading", f"lv{level}_must_bold", raw)) == (True, expected, display, None)


@pytest.mark.unit
def test_level_bold_that_cannot_be_judged_is_rejected(specs: dict):
    result = _norm(specs, "heading", "lv1_must_bold", "待定")
    assert not result.ok and "无法判断该级是否加粗" in result.error


@pytest.mark.unit
def test_level_bold_left_empty_is_not_set(specs: dict):
    assert _outcome(_norm(specs, "heading", "lv1_must_bold", "")) == (True, None, "未设置", None)


# ---------------------------------------------------------------------------
# 枚举
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("group_key", "item_key", "raw", "value", "display"),
    [
        ("pagesetup", "paper", "A4（21×29.7cm）", "A4", "A4（21×29.7cm）"),
        ("pagesetup", "paper", "A4", "A4", "A4（21×29.7cm）"),
        ("pagesetup", "paper", "A4纸", "A4", "A4（21×29.7cm）"),
        ("pagesetup", "paper", "a4(21×29.7cm)", "A4", "A4（21×29.7cm）"),
        ("pagesetup", "paper", "A3", "A3", "A3"),
        ("pagesetup", "orientation", "纵向", "portrait", "纵向"),
        ("pagesetup", "orientation", "横向", "landscape", "横向"),
        ("pagesetup", "orientation", "PORTRAIT", "portrait", "纵向"),
        ("body", "align", "左对齐", "left", "左对齐"),
        ("body", "align", "居中", "center", "居中"),
        ("body", "align", "居中对齐", "center", "居中"),
        ("body", "align", "两端对齐", "both", "两端对齐"),
        ("body", "align", "两端", "both", "两端对齐"),
        ("body", "align", "LEFT", "left", "左对齐"),
        ("heading", "align", "居中", "center", "居中"),
        ("heading", "lv1_align", "居中", "center", "居中"),
        ("figure", "tbl_text_align", "左对齐", "left", "左对齐"),
        ("figure", "caption_align", "两端对齐", "both", "两端对齐"),
        ("figure", "cell_valign", "居中", "center", "居中"),
        ("figure", "figure_unit_align", "右对齐", "right", "右对齐"),
        ("pagesetup", "cover_align", "居中", "center", "居中"),
        ("pagesetup", "page_num_align", "居中", "center", "居中"),
        ("pagesetup", "cover_valign", "顶行", "top", "顶行"),
        ("body", "text_direction", "横排从左到右", "lrtb", "横排从左到右"),
        ("figure", "img_wrap", "上下型环绕", "topAndBottom", "上下型环绕"),
        ("figure", "img_wrap", "嵌入型（禁止浮动/环绕）", "inline", "嵌入型（禁止浮动/环绕）"),
        ("figure", "img_wrap", "嵌入型", "inline", "嵌入型（禁止浮动/环绕）"),
    ],
)
def test_select_matches_option_label_or_value(specs: dict, group_key: str, item_key: str, raw, value, display: str):
    assert _outcome(_norm(specs, group_key, item_key, raw)) == (True, value, display, None)


@pytest.mark.unit
def test_select_returns_the_option_value_even_when_the_label_is_long(specs: dict):
    assert _norm(specs, "heading", "number_style", "std7").value == "std7"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("group_key", "item_key", "raw"),
    [("pagesetup", "paper", "A6"), ("pagesetup", "paper", "B5纸"), ("pagesetup", "orientation", "竖向"), ("body", "align", "靠左"), ("pagesetup", "cover_valign", "居中")],
)
def test_unknown_option_is_rejected_and_lists_the_choices(specs: dict, group_key: str, item_key: str, raw: str):
    result = _norm(specs, group_key, item_key, raw)
    assert not result.ok
    assert result.error.startswith(f"无法识别的选项「") and "不在可选项里" in result.error
    assert result.display == raw


@pytest.mark.unit
def test_paper_choices_are_named_in_the_error(specs: dict):
    result = _norm(specs, "pagesetup", "paper", "A6")
    assert "A4（21×29.7cm） / A3 / A5 / Letter" in result.error


@pytest.mark.unit
def test_option_matching_both_a_value_and_a_label_is_ambiguous():
    spec = FieldSpec(group_key="x", item_key="y", field_type="select", options=(("x", "同"), ("同", "异")))
    result = normalize_requirement(spec, "同")
    assert not result.ok and "对应多个选项" in result.error


# ---------------------------------------------------------------------------
# 字号（机器值是半磅值）
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("group_key", "item_key", "raw", "value", "display"),
    [
        ("body", "size_half_points", "四号（14磅）", 28, "四号（14磅）"),
        ("body", "size_half_points", "小四（12磅）", 24, "小四（12磅）"),
        ("body", "size_half_points", "小三（15磅）", 30, "小三（15磅）"),
        ("body", "size_half_points", "五号（10.5磅）", 21, "五号（10.5磅）"),
        ("body", "size_half_points", "初号（42磅）", 84, "初号（42磅）"),
        ("body", "size_half_points", "八号（5磅）", 10, "八号（5磅）"),
        ("body", "size_half_points", "四号", 28, "四号（14磅）"),
        ("body", "size_half_points", "四号字", 28, "四号（14磅）"),
        ("body", "size_half_points", "3号", 32, "三号（16磅）"),
        ("body", "size_half_points", "小4", 24, "小四（12磅）"),
        ("body", "size_half_points", "小四号", 24, "小四（12磅）"),
        ("body", "size_half_points", "14磅", 28, "四号（14磅）"),
        ("body", "size_half_points", "12pt", 24, "小四（12磅）"),
        ("body", "size_half_points", "13磅", 26, "13磅"),
        ("body", "size_half_points", "28", 28, "四号（14磅）"),  # 裸数字按半磅值
        ("body", "size_half_points", 28, 28, "四号（14磅）"),
        ("pagesetup", "page_num_size", "小五（9磅）", 18, "小五（9磅）"),
        ("pagesetup", "cover_size", "二号（22磅）", 44, "二号（22磅）"),
        ("toc", "toc_size", "三号（16磅）", 32, "三号（16磅）"),
        ("heading", "lv1_size", "三号（16磅）", 32, "三号（16磅）"),
        ("figure", "caption_size_half_points", "四号（14磅）", 28, "四号（14磅）"),
    ],
)
def test_size_names_and_points_become_half_points(specs: dict, group_key: str, item_key: str, raw, value: int, display: str):
    assert _outcome(_norm(specs, group_key, item_key, raw)) == (True, value, display, None)


@pytest.mark.unit
@pytest.mark.parametrize(("name", "points"), CHINESE_SIZES)
def test_every_chinese_size_name_is_known(specs: dict, name: str, points: float):
    raw = f"{name}（{points:g}磅）"
    assert _outcome(_norm(specs, "body", "size_half_points", raw)) == (True, int(points * 2), raw, None)


@pytest.mark.unit
def test_bare_number_that_reads_like_points_warns_about_the_half_point_reading(specs: dict):
    result = _norm(specs, "body", "size_half_points", "14")
    assert _outcome(result) == (True, 14, "7磅", None)
    assert result.warnings == ["裸数字「14」按半磅值理解（= 7 磅）；若指 14 磅（四号）请写「14磅」"]


@pytest.mark.unit
@pytest.mark.parametrize("raw", ["0", "0磅"])
def test_size_zero_means_not_set(specs: dict, raw: str):
    result = _norm(specs, "pagesetup", "page_num_size", raw)
    assert _outcome(result) == (True, None, "未设置", None)
    assert any("未设置" in warning for warning in result.warnings)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "fragment"),
    [("四号（15磅）", "不一致"), ("九号", "无法识别的字号"), ("abc", "无法识别的字号"), ("14.5", "不是整数"), ("-3", "无法识别的字号"), ("四号（14磅）、五号", "无法识别的字号")],
)
def test_size_that_cannot_be_read_is_rejected(specs: dict, raw: str, fragment: str):
    result = _norm(specs, "body", "size_half_points", raw)
    assert not result.ok and fragment in result.error


# ---------------------------------------------------------------------------
# 字体
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("宋体", ["宋体"]),
        ("仿宋_GB2312", ["仿宋_GB2312"]),
        ("仿宋-GB2312", ["仿宋_GB2312"]),
        ("宋体、黑体", ["宋体", "黑体"]),
        ("宋体,黑体", ["宋体", "黑体"]),
        ("宋体, 黑体", ["宋体", "黑体"]),
        ("宋体/黑体", ["宋体", "黑体"]),
        ("宋体；黑体", ["宋体", "黑体"]),
        ("宋体、宋体", ["宋体"]),
        ("宋体、", ["宋体"]),
        (" 楷体 ", ["楷体"]),
        ("times new roman", ["Times New Roman"]),
        ("TIMES  NEW   ROMAN", ["Times New Roman"]),
        ("Arial", ["Arial"]),
        ("arial、宋体", ["Arial", "宋体"]),
    ],
)
def test_font_names_are_split_and_canonicalised(specs: dict, raw: str, expected: list[str]):
    key = "west_font_names" if "times" in raw.lower() or "arial" in raw.lower() else "font_names"
    assert _outcome(_norm(specs, "body", key, raw)) == (True, expected, "、".join(expected), None)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("group_key", "item_key"),
    [("pagesetup", "cover_font"), ("pagesetup", "page_num_font"), ("toc", "toc_font"), ("heading", "font_names"), ("heading", "lv1_font"), ("figure", "font_names"), ("figure", "caption_font_names"), ("heading", "west_font_names"), ("figure", "west_font_names")],
)
def test_every_font_item_reads_a_font_list(specs: dict, group_key: str, item_key: str):
    assert _outcome(_norm(specs, group_key, item_key, "仿宋_GB2312")) == (True, ["仿宋_GB2312"], "仿宋_GB2312", None)


# ---------------------------------------------------------------------------
# 关键词 / 特殊标点
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "expected"),
    [("LOGO、法人、授权人姓名", ["LOGO", "法人", "授权人姓名"]), ("a,b；c，d", ["a", "b", "c", "d"]), ("法人\n授权人", ["法人", "授权人"]), ("法人、法人", ["法人"]), ("LOGO、 法人", ["LOGO", "法人"])],
)
def test_keywords_are_split_and_deduplicated(specs: dict, raw: str, expected: list[str]):
    assert _outcome(_norm(specs, "content", "extra_keywords", raw)) == (True, expected, "、".join(expected), None)


@pytest.mark.unit
def test_special_puncts_split_on_whitespace_and_keep_full_width_characters(specs: dict):
    assert _norm(specs, "body", "special_puncts", "★ ☆ ▲").value == ["★", "☆", "▲"]
    # 全角「￥」「＠」与半角是两个字符，不能被顺手转成半角
    assert _norm(specs, "body", "special_puncts", "￥、＠").value == ["￥", "＠"]
    assert _norm(specs, "body", "special_puncts", "￥＠").value == ["￥＠"]
    assert [ord(char) for char in _norm(specs, "body", "special_puncts", "￥").value[0]] == [0xFFE5]


@pytest.mark.unit
@pytest.mark.parametrize("raw", [["宋体"], {"font": "宋体"}, ("宋体",)])
def test_non_text_requirement_is_rejected(specs: dict, raw):
    result = _norm(specs, "body", "font_names", raw)
    assert not result.ok and "要求取值应为文字" in result.error


# ---------------------------------------------------------------------------
# 行距
# ---------------------------------------------------------------------------

_EXACT_25 = {"rule": "exact", "pt": 25.0}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "value", "display", "warns"),
    [
        ("固定值25磅", {"rule": "exact", "pt": 25.0}, "固定值25磅", False),
        ("25磅", {"rule": "exact", "pt": 25.0}, "固定值25磅", False),
        ("28磅", {"rule": "exact", "pt": 28.0}, "固定值28磅", False),
        ("固定值28.5磅", {"rule": "exact", "pt": 28.5}, "固定值28.5磅", False),
        ("25", {"rule": "exact", "pt": 25.0}, "固定值25磅", False),
        ("25PT", {"rule": "exact", "pt": 25.0}, "固定值25磅", False),
        ("固定值 25 磅。", {"rule": "exact", "pt": 25.0}, "固定值25磅", False),
        ("1.5倍行距", {"rule": "multiple", "multiple": 1.5}, "1.5倍行距", False),
        ("1.5倍", {"rule": "multiple", "multiple": 1.5}, "1.5倍行距", False),
        ("1.15倍行距", {"rule": "multiple", "multiple": 1.15}, "1.15倍行距", False),
        ("单倍行距", {"rule": "single"}, "单倍行距", False),
        ("单倍", {"rule": "single"}, "单倍行距", False),
        ("1倍行距", {"rule": "single"}, "单倍行距", False),
        ("双倍行距", {"rule": "multiple", "multiple": 2.0}, "2倍行距", False),
        ("两倍行距", {"rule": "multiple", "multiple": 2.0}, "2倍行距", False),
        ("exact25", {"rule": "exact", "pt": 25.0}, "固定值25磅", False),
        ("exact28.5", {"rule": "exact", "pt": 28.5}, "固定值28.5磅", False),
        ("auto15", {"rule": "multiple", "multiple": 1.5}, "1.5倍行距", False),
        ("auto115", {"rule": "multiple", "multiple": 1.15}, "1.15倍行距", False),
        ("auto2", {"rule": "multiple", "multiple": 2.0}, "2倍行距", False),
        ("auto", {"rule": "single"}, "单倍行距", False),
    ],
)
def test_line_spacing_writings(specs: dict, raw: str, value: dict, display: str, warns: bool):
    result = _norm(specs, "paragraph", "line_spacing", raw)
    assert _outcome(result) == (True, value, display, None)
    assert bool(result.warnings) is warns


@pytest.mark.unit
@pytest.mark.parametrize(("raw", "fragment"), [("最小值20磅", "无法识别的行距写法"), ("0倍", "须大于 0"), ("固定值0磅", "须大于 0"), ("abc", "无法识别的行距写法")])
def test_line_spacing_that_cannot_be_read_is_rejected(specs: dict, raw: str, fragment: str):
    result = _norm(specs, "paragraph", "line_spacing", raw)
    assert not result.ok and fragment in result.error


@pytest.mark.unit
def test_bare_small_number_in_line_spacing_is_read_as_points_with_a_warning(specs: dict):
    result = _norm(specs, "paragraph", "line_spacing", "1.5")
    assert _outcome(result) == (True, {"rule": "exact", "pt": 1.5}, "固定值1.5磅", None)
    assert any("按固定值 1.5 磅理解" in warning for warning in result.warnings)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("group_key", "item_key"),
    [("paragraph", "line_spacing"), ("figure", "caption_line_spacing"), ("figure", "tbl_line_spacing"), ("heading", "line_spacing_pt"), ("toc", "toc_line_spacing_pt")],
)
def test_every_line_spacing_item_is_read_the_same_way(specs: dict, group_key: str, item_key: str):
    assert _outcome(_norm(specs, group_key, item_key, "固定值28磅")) == (True, {"rule": "exact", "pt": 28.0}, "固定值28磅", None)


# ---------------------------------------------------------------------------
# 数值：边距 / 装订线 / 页数 / 级数 / 百分比 / 磅值
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("group_key", "item_key", "raw", "value", "display", "warns"),
    [
        ("pagesetup", "margin_top_cm", "3厘米", 3, "3厘米", False),
        ("pagesetup", "margin_top_cm", "3.0厘米", 3, "3厘米", False),
        ("pagesetup", "margin_top_cm", "2.54厘米", 2.54, "2.54厘米", False),
        ("pagesetup", "margin_top_cm", "2.5 厘米", 2.5, "2.5厘米", False),
        ("pagesetup", "margin_top_cm", "2.54cm", 2.54, "2.54厘米", False),
        ("pagesetup", "margin_top_cm", "25.4mm", 2.54, "2.54厘米", True),
        ("pagesetup", "margin_top_cm", "2.54", 2.54, "2.54厘米", False),
        ("pagesetup", "margin_top_cm", 2.5, 2.5, "2.5厘米", False),
        ("pagesetup", "gutter_cm", "0.3-0.6厘米", {"min": 0.3, "max": 0.6}, "0.3-0.6厘米", False),
        ("pagesetup", "gutter_cm", "0.3～0.6厘米", {"min": 0.3, "max": 0.6}, "0.3-0.6厘米", False),
        ("pagesetup", "gutter_cm", "0.3至0.6厘米", {"min": 0.3, "max": 0.6}, "0.3-0.6厘米", False),
        ("pagesetup", "gutter_cm", "0.3-0.6", {"min": 0.3, "max": 0.6}, "0.3-0.6厘米", False),
        ("pagesetup", "header_margin_cm", "1.5厘米", 1.5, "1.5厘米", False),
        ("other", "max_pages", "2000页", 2000, "2000页", False),
        ("other", "max_pages", "1,000页", 1000, "1000页", False),
        ("heading", "max_levels", "7级", 7, "7级", False),
        ("heading", "min_outline_levels", "1级", 1, "1级", False),
        ("paragraph", "max_outline_level", "1级", 1, "1级", False),
        ("body", "char_scale", "100%", 100, "100%", False),
        ("body", "char_scale", "100", 100, "100%", False),
        ("figure", "tbl_line_width_pt", "0.5磅", 0.5, "0.5磅", False),
        ("figure", "tbl_line_width_pt", "0.5PT", 0.5, "0.5磅", False),
        ("figure", "shape_line_exact_pt", "2磅", 2, "2磅", False),
        ("figure", "min_text_len", "2字", 2, "2字", False),
    ],
)
def test_numbers_with_units(specs: dict, group_key: str, item_key: str, raw, value, display: str, warns: bool):
    result = _norm(specs, group_key, item_key, raw)
    assert _outcome(result) == (True, value, display, None)
    assert type(result.value) is type(value)
    assert bool(result.warnings) is warns


@pytest.mark.unit
def test_millimetres_are_converted_with_a_note(specs: dict):
    result = _norm(specs, "pagesetup", "margin_top_cm", "25.4mm")
    assert result.warnings == ["单位「毫米」已换算成厘米"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("group_key", "item_key", "raw", "fragment"),
    [
        ("pagesetup", "margin_top_cm", "-3厘米", "无法识别的数值"),
        ("pagesetup", "margin_top_cm", "3英寸", "无法识别的单位"),
        ("pagesetup", "margin_top_cm", "3厘米左右", "无法识别的单位"),
        ("pagesetup", "margin_top_cm", "2字符", "不一致，无法换算"),
        ("other", "max_pages", "2000字", "不一致，无法换算"),
        ("pagesetup", "gutter_cm", "0.6-0.3厘米", "区间下限"),
        ("pagesetup", "margin_top_cm", "abc", "无法识别的数值"),
        ("pagesetup", "margin_top_cm", "上边距2.5厘米", "无法识别的数值"),
    ],
)
def test_number_that_cannot_be_read_is_rejected(specs: dict, group_key: str, item_key: str, raw: str, fragment: str):
    result = _norm(specs, group_key, item_key, raw)
    assert not result.ok and fragment in result.error


# ---------------------------------------------------------------------------
# 缩进（按字符）
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("group_key", "item_key", "raw", "value", "display"),
    [
        ("body", "first_line_indent_chars", "2.0", 2, "2字符"),
        ("body", "first_line_indent_chars", "2字符", 2, "2字符"),
        ("body", "first_line_indent_chars", "0字符", 0, "0字符"),
        ("body", "first_line_indent_chars", "0.0", 0, "0字符"),
        ("heading", "indent_chars", "0.0", 0, "0字符"),
        ("heading", "lv2_indent_chars", "2字符", 2, "2字符"),
        ("figure", "caption_indent_chars", "2字符", 2, "2字符"),
        ("figure", "figure_unit_indent_chars", "2字符", 2, "2字符"),
    ],
)
def test_indents_in_characters(specs: dict, group_key: str, item_key: str, raw, value: int, display: str):
    assert _outcome(_norm(specs, group_key, item_key, raw)) == (True, value, display, None)


@pytest.mark.unit
def test_indent_in_a_unit_that_cannot_be_converted_is_rejected(specs: dict):
    result = _norm(specs, "figure", "caption_indent_chars", "0.5厘米")
    assert not result.ok and "不一致，无法换算" in result.error


# ---------------------------------------------------------------------------
# 「同正文」与「继承通用设置」
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("item_key", "target"),
    [
        ("caption_font_names", ("body", "font_names")),
        ("caption_size_half_points", ("body", "size_half_points")),
        ("caption_align", ("body", "align")),
        ("caption_indent_chars", ("body", "first_line_indent_chars")),
        ("caption_line_spacing", ("paragraph", "line_spacing")),
        ("figure_unit_align", ("body", "align")),
    ],
)
def test_same_as_body_inherits_the_body_item(specs: dict, item_key: str, target: tuple[str, str]):
    for raw in ("同正文", "（同正文）", "同正文。", "inherit"):
        assert _outcome(_norm(specs, "figure", item_key, raw)) == (True, None, "同正文", target), raw


@pytest.mark.unit
@pytest.mark.parametrize(
    ("item_key", "body_target", "generic_target"),
    [
        ("lv1_size", ("body", "size_half_points"), ("heading", "size_half_points")),
        ("lv7_size", ("body", "size_half_points"), ("heading", "size_half_points")),
        ("lv1_align", ("body", "align"), ("heading", "align")),
        ("lv7_align", ("body", "align"), ("heading", "align")),
        ("lv1_font", None, ("heading", "font_names")),
        ("lv1_indent_chars", None, ("heading", "indent_chars")),
    ],
)
def test_level_overrides_inherit_from_body_or_the_generic_setting(specs: dict, item_key: str, body_target, generic_target):
    if body_target is not None:
        assert _outcome(_norm(specs, "heading", item_key, "（同正文）")) == (True, None, "同正文", body_target)
    assert _outcome(_norm(specs, "heading", item_key, "继承通用设置")) == (True, None, "继承通用设置", generic_target)
    assert _norm(specs, "heading", item_key, "").inherit_from == generic_target  # 留空 = 继承通用


@pytest.mark.unit
def test_level_size_zero_is_the_generic_setting_option(specs: dict):
    assert _outcome(_norm(specs, "heading", "lv1_size", "0")) == (True, None, "继承通用设置", ("heading", "size_half_points"))
    assert _outcome(_norm(specs, "heading", "lv1_size", "body")) == (True, None, "同正文", ("body", "size_half_points"))


@pytest.mark.unit
def test_same_as_body_on_an_item_without_that_relation_is_rejected(specs: dict):
    result = _norm(specs, "body", "font_names", "同正文")
    assert not result.ok and result.error == "本项不支持「同正文」"
    result = _norm(specs, "heading", "size_half_points", "继承通用设置")
    assert not result.ok and result.error == "本项不支持「继承通用设置」"


@pytest.mark.unit
def test_inherit_targets_only_point_at_items_that_exist(specs: dict):
    for (_, item_key), targets in INHERIT_TARGETS.items():
        for target in (targets.body, targets.generic):
            assert target is None or target in specs, f"{item_key} 的继承目标 {target} 不在目录里"


@pytest.mark.unit
def test_empty_marker_on_a_same_as_body_item_resolves_to_inherit(specs: dict):
    # 模板库规则表里有 3 行把题注字体写成「（空）」；目录的空值口径是「同正文」
    result = _norm(specs, "figure", "caption_font_names", "（空）")
    assert _outcome(result) == (True, None, "同正文", ("body", "font_names"))
    assert result.warnings == ["要求为「(空)」，按空值口径「同正文」处理"]


# ---------------------------------------------------------------------------
# 空值
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("item_key", "target"),
    [
        ("caption_font_names", ("body", "font_names")),
        ("caption_size_half_points", ("body", "size_half_points")),
        ("caption_align", ("body", "align")),
        ("caption_indent_chars", ("body", "first_line_indent_chars")),
        ("caption_line_spacing", ("paragraph", "line_spacing")),
        ("figure_unit_align", ("body", "align")),
        ("figure_unit_indent_chars", ("body", "first_line_indent_chars")),
    ],
)
def test_leaving_a_same_as_body_item_empty_inherits_the_body_item(specs: dict, item_key: str, target: tuple[str, str]):
    result = _norm(specs, "figure", item_key, "")
    assert _outcome(result) == (True, None, "同正文", target), item_key
    assert result.warnings == []  # 真留空按默认口径走，不需要解释


@pytest.mark.unit
@pytest.mark.parametrize(
    ("group_key", "item_key"),
    [("body", "font_names"), ("pagesetup", "page_num_align"), ("pagesetup", "margin_top_cm"), ("heading", "lv1_must_bold"), ("body", "size_half_points")],
)
@pytest.mark.parametrize("raw", ["", None, "（空）", "空", "-", "—"])
def test_empty_without_inherit_semantics_is_not_set_with_a_note(specs: dict, group_key: str, item_key: str, raw):
    result = _norm(specs, group_key, item_key, raw)
    assert _outcome(result) == (True, None, "未设置", None)
    assert any("未设置" in warning for warning in result.warnings)


@pytest.mark.unit
def test_empty_keywords_is_not_set_like_every_other_non_check_item(specs: dict):
    result = _norm(specs, "content", "extra_keywords", "")
    assert _outcome(result) == (True, None, "未设置", None)
    assert result.warnings == ["要求为空，按未设置处理"]


# ---------------------------------------------------------------------------
# 语料回归：官方方案库 28 省、54 条方案、1,189 个检查项
# ---------------------------------------------------------------------------


def _registries(sources: dict[str, dict]) -> dict[str, Counter]:
    """各省 sources JSON 里的两本登记簿（键都带省份与方案编号）。

    unmapped：对不上目录的行，登记在 ``unmapped_items``；gaps：对上了目录但「要求」写法规范化不了的行，
    登记在 ``value_gaps``（``item`` 写作「分组 | 检测项」）。
    """
    unmapped: Counter = Counter()
    gaps: Counter = Counter()
    for province, data in sources.items():
        for scheme in data.get("schemes") or []:
            for entry in scheme.get("unmapped_items") or []:
                unmapped[(province, scheme.get("id"), entry.get("group", ""), entry.get("label", ""))] += 1
            for entry in scheme.get("value_gaps") or []:
                group, _, label = (entry.get("item") or "").partition(" | ")
                gaps[(province, scheme.get("id"), group, label, entry.get("value", ""))] += 1
    return {"unmapped": unmapped, "gaps": gaps}


def _run_corpus(specs: dict, index: dict, tables: list[RuleTable], registries: dict) -> dict:
    """把语料逐行过一遍：先对目录，再规范化。

    返回：各字段类型的行数 / 成功数、给过提示的、对不上目录的行（按 省 + 方案 + 分组 + 检测项 计数）、
    登记过的取值缺口、登记之外的失败，以及每行「标题序号规则」的结果。
    """
    run = {
        "by_type": Counter(), "ok_by_type": Counter(), "warned": Counter(),
        "unmapped": Counter(), "gapped": Counter(), "failures": [], "number_style": [],
    }
    for table in tables:
        for item in table.items:
            key = resolve_item(index, item.group, item.label)
            if key is None:
                run["unmapped"][(table.province, table.scheme_id, item.group, item.label)] += 1
                continue
            spec = specs[key]
            run["by_type"][spec.field_type] += 1
            result = normalize_requirement(spec, item.value)
            if item.label == "标题序号规则":
                run["number_style"].append((table.province, table.scheme_id, item.value, result))
            if not result.ok:
                gap = (table.province, table.scheme_id, item.group, item.label, item.value)
                if registries["gaps"].get(gap):
                    run["gapped"][gap] += 1
                else:
                    run["failures"].append(
                        f"{table.province} {table.scheme_id} {key[0]}.{key[1]} | {item.label} | {item.value!r} → {result.error}"
                    )
                continue
            run["ok_by_type"][spec.field_type] += 1
            if result.warnings:
                run["warned"][(item.label, item.value)] += 1
            # 机器值的类型跟字段类型对得上（继承 / 未设置时为 None）
            value = result.value
            if result.inherit_from is None and value is not None:
                assert spec.field_type != "check" or isinstance(value, bool), (key, item.value)
                assert spec.field_type not in ("font", "textarea") or isinstance(value, list), (key, item.value)
            assert result.display, (key, item.value)
    # 登记簿与实际对账：对不上目录却没登记的 / 登记成对不上、实际却对上了的
    run["unregistered"] = run["unmapped"] - registries["unmapped"]
    run["stale_unmapped"] = registries["unmapped"] - run["unmapped"]
    return run


@pytest.mark.unit
def test_official_library_parses_resolves_and_normalizes(specs: dict, index: dict, tables: list[RuleTable], sources: dict):
    # 规模护栏：官方方案库变了（加省、加方案）要先重跑一遍，确认新增的行都走得通、登记全，再改上面的常数
    assert len(sources) == CORPUS_PROVINCES and len({table.province for table in tables}) == CORPUS_MD_PROVINCES
    assert len(tables) == CORPUS_SCHEMES
    items = [item for table in tables for item in table.items]
    assert len(items) == CORPUS_INSTANCES
    assert not [(table.province, table.scheme_id, line) for table in tables for line in table.unparsed]
    # 每条方案都有编号、元数据行与录入说明（格式见 sales/scripts/blind-rules/COLLECT_GUIDE.md §6）
    assert all(table.scheme_id and table.meta.startswith("- 核对") and table.note.startswith("**录入说明**") for table in tables)
    # 检查项表不写等级：每一行的「等级」列都是空的（写了个等级就是写错了）
    assert dict(Counter(item.level for item in items)) == CORPUS_LEVELS
    # 方案编号与 sources JSON 的方案 id、顺序、条数一一对应——登记簿按方案编号记，对不上就查不了登记
    for province, data in sources.items():
        mine = [table for table in tables if table.province == province]
        assert [table.scheme_id for table in mine] == [scheme["id"] for scheme in data["schemes"]], province
        assert [len(table.items) for table in mine] == [scheme["item_count"] for scheme in data["schemes"]], province

    registries = _registries(sources)
    run = _run_corpus(specs, index, tables, registries)
    mapped = sum(run["by_type"].values())
    unmapped = sum(run["unmapped"].values())
    print(f"\n官方方案库语料：{len(items)} 行，对上目录 {mapped} 行、对不上 {unmapped} 行")
    print("对上目录的按字段类型：", dict(run["by_type"].most_common()), "；规范化成功：", dict(run["ok_by_type"].most_common()))
    print(
        "取值写法待规范化支持（value_gaps）：",
        [f"{province} {scheme} {group} | {label} = {value!r}" for province, scheme, group, label, value in run["gapped"]],
    )
    print("解析时给了提示的：", [f"{label} | {value!r} ×{count}" for (label, value), count in run["warned"].most_common()])
    print("登记成对不上目录、实际对上了的：", [f"{key} ×{count}" for key, count in run["stale_unmapped"].items()])

    assert mapped + unmapped == CORPUS_INSTANCES
    # 对不上目录的行不规范化、跳过；但每一行都得在 unmapped_items 里登记过（没登记的要么是名字写错，要么是目录改了别名）
    assert unmapped == CORPUS_UNMAPPED_ROWS
    unregistered = "\n".join(f"{key} ×{count}" for key, count in sorted(run["unregistered"].items()))
    assert not run["unregistered"], "对不上目录、又没在 sources JSON 的 unmapped_items 里登记的行：\n" + unregistered
    # 对得上目录的行取值全部可规范化：例外只有 value_gaps 里登记过的那几行，且登记的每一行都确实规范化不了（没有过期登记）
    assert not run["failures"], "对得上目录、取值规范化不了、也没登记的行：\n" + "\n".join(run["failures"])
    assert sum(run["gapped"].values()) == CORPUS_VALUE_GAPS
    assert set(run["gapped"]) == set(registries["gaps"]), "value_gaps 里有已经能规范化的过期登记"
    # 语料里「要求」留空的行（页数由招标人填、只说「统一字体」没给数值）都需要解释，且解释方式固定
    assert run["warned"] == CORPUS_EMPTY_VALUES


@pytest.mark.unit
def test_rows_that_copied_the_arabic_number_style_label_normalize(specs: dict, tables: list[RuleTable]):
    """「全阿拉伯多级」的 2 行（贵州 06-1、06-2）写的是选项标签：目录副本把标签改对之后必须逐字对得上。"""
    rows = [(table.province, item) for table in tables for item in table.items if item.label == "标题序号规则" and item.value == ARABIC_NUMBER_STYLE]
    assert Counter(province for province, _ in rows) == ARABIC_LABEL_ROWS
    spec = specs[("heading", "number_style")]
    assert dict(spec.options)["arabic"] == ARABIC_NUMBER_STYLE
    for province, item in rows:
        result = normalize_requirement(spec, item.value)
        assert (result.ok, result.value, result.error) == (True, "arabic", None), province
    # 旧数据里那个笔误的标签（三级示例写作 1.1.3）不在目录里了
    assert not any("1.1.3" in label for _, label in spec.options)


@pytest.mark.unit
def test_registries_are_a_real_safety_valve_not_a_no_op(specs: dict, index: dict, tables: list[RuleTable], sources: dict, monkeypatch):
    """故意让一个取值解析失败、一个检测项认不出来，验证登记簿三件事都拦得住：没登记的报出来、登记了的放行并计数、过期登记能被发现。"""
    real = normalize_requirement
    sentinel = "A4"  # 语料里每个省都有的「纸张大小 = A4」行
    broken = NormalizedValue(ok=False, value=None, display=sentinel, error="测试：故意解析失败")

    def fake(spec: FieldSpec, raw) -> NormalizedValue:
        return broken if raw == sentinel else real(spec, raw)

    monkeypatch.setitem(globals(), "normalize_requirement", fake)
    registries = _registries(sources)
    sentinel_rows = {
        (table.province, table.scheme_id, item.group, item.label)
        for table in tables
        for item in table.items
        if item.value == sentinel and resolve_item(index, item.group, item.label)
    }
    assert sentinel_rows, "语料里要有「= A4」且对得上目录的行，才做得了这个试验"

    # 没在 value_gaps 里登记：必须报出来
    run = _run_corpus(specs, index, tables, registries)
    assert sum(f"| {sentinel!r}" in line for line in run["failures"]) == len(sentinel_rows)
    assert sum(run["gapped"].values()) == CORPUS_VALUE_GAPS
    # 写进 value_gaps：放行，并计入取值缺口
    for key in sentinel_rows:
        registries["gaps"][(*key, sentinel)] += 1
    run = _run_corpus(specs, index, tables, registries)
    assert run["failures"] == []
    assert sum(run["gapped"].values()) == CORPUS_VALUE_GAPS + len(sentinel_rows)
    # value_gaps 里有语料中已经不缺的条目：过期登记要能被发现
    stale_gap = ("测试", "00-0", "页面设置", "纸张大小", "过期条目")
    registries["gaps"][stale_gap] += 1
    run = _run_corpus(specs, index, tables, registries)
    assert set(registries["gaps"]) - set(run["gapped"]) == {stale_gap}

    # 检测项认不出来（当成目录少了「纸张大小」）：行进了「对不上目录」，没登记就必须报出来
    real_resolve = resolve_item

    def blind(group_index, group, label):
        return None if label == "纸张大小" else real_resolve(group_index, group, label)

    monkeypatch.setitem(globals(), "normalize_requirement", real)
    monkeypatch.setitem(globals(), "resolve_item", blind)
    run = _run_corpus(specs, index, tables, registries)
    assert {key[2:] for key in run["unregistered"]} == {("页面设置", "纸张大小")}
    for key in run["unregistered"]:
        registries["unmapped"][key] += 1
    run = _run_corpus(specs, index, tables, registries)
    assert run["unregistered"] == {}
    # 登记成对不上、实际对得上：列在 stale_unmapped 里，供人清理登记簿
    stale_unmapped = ("测试", "00-0", "页面设置", "纸张大小")
    registries["unmapped"][stale_unmapped] += 1
    run = _run_corpus(specs, index, tables, registries)
    assert run["stale_unmapped"][stale_unmapped] == 1
