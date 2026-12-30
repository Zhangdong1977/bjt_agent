"""任务 05 单测共用的样本：一份手拼的小检测项目录 schema、按它建好的目录、假模型的输出。

手拼的 schema 只保留任务 05 用得到的字段形状（分组、字段、别名、选项、等级、legacy / hidden 标记），
每个断言依赖的字段一目了然；真实模板库文件只在一个冒烟式的用例里读一次。
"""

from __future__ import annotations

import json
from typing import Any

from backend.services.blind_check_scheme_catalog import SchemeCatalog, build_catalog


def synthetic_schema() -> dict[str, Any]:
    """八个分组各放几个字段，覆盖任务 05 要分辨的情形（别名、旧口径、隐藏、括注中文名、关闭等级）。"""
    size_options = [[28, "四号（14磅）"], [24, "小四（12磅）"], [21, "五号（10.5磅）"]]
    return {
        "rules_version": 2,
        "fetched_at": "2026-12-17T00:00:00Z",
        "rule_schema": {
            "pagesetup": {
                "label": "页面设置",
                "fields": [
                    {"key": "paper", "label": "纸张大小", "type": "select", "level": "fatal", "default": "A4",
                     "options": [["A4", "A4（21×29.7cm）"], ["A3", "A3"]], "alias": ["纸张大小", "页面大小"]},
                    {"key": "margin_top_cm", "label": "页上边距", "type": "num", "unit": "厘米", "level": "normal", "default": 3,
                     "alias": ["页上边距", "上边距"]},
                    {"key": "margin_bottom_cm", "label": "页下边距", "type": "num", "unit": "厘米", "level": "normal", "default": 3,
                     "alias": ["页下边距", "下边距"]},
                    {"key": "no_cover", "label": "不允许添加封面", "type": "check", "level": "normal", "default": True},
                    {"key": "cover_blank", "label": "封面必须为空白页", "type": "check", "level": "off", "default": False,
                     "alias": ["封面为空白页"]},
                    {"key": "legacy_thing", "label": "旧口径项", "type": "check", "level": "info", "legacy": True,
                     "alias": ["单位对齐方式"]},
                    {"key": "hidden_thing", "label": "隐藏项", "type": "check", "level": "info", "hidden": True},
                    {"key": "old_west", "label": "西文跟随中文字体（旧）", "type": "check", "level": "info",
                     "alias": ["检查西文字体"]},
                ],
            },
            "toc": {
                "label": "目录",
                "fields": [
                    {"key": "caption_align", "label": "附表/附图标题对齐方式（同正文）", "type": "select", "level": "fatal",
                     "options": [["inherit", "同正文"], ["left", "左对齐"], ["center", "居中"]], "alias": ["表题对齐方式"]},
                    {"key": "no_toc", "label": "不允许设置目录", "type": "check", "level": "fatal", "default": True},
                ],
            },
            "heading": {
                "label": "标题",
                "fields": [
                    {"key": "lv1_font", "label": "一级标题字体", "type": "font", "level": "fatal", "default": []},
                    {"key": "lv1_size", "label": "一级标题字号", "type": "select", "level": "fatal", "default": 0, "options": size_options},
                    {"key": "no_bold", "label": "不允许标题加粗", "type": "check", "level": "fatal", "default": True},
                ],
            },
            "body": {
                "label": "正文",
                "fields": [
                    {"key": "font_names", "label": "正文字体", "type": "font", "level": "fatal", "default": ["宋体"],
                     "alias": ["正文字体", "正文所用文字"]},
                    {"key": "size_half_points", "label": "正文字号", "type": "select", "level": "fatal", "default": 28,
                     "options": size_options, "alias": ["正文字号"]},
                ],
            },
            "paragraph": {
                "label": "段落",
                "fields": [
                    {"key": "line_spacing", "label": "行距", "type": "select", "level": "fatal", "default": "exact25",
                     "options": [["auto", "单倍行距"], ["auto15", "1.5倍行距"], ["exact25", "固定值25磅"]],
                     "alias": ["行距", "行间距", "行距方式"]},
                ],
            },
            "figure": {
                "label": "图表",
                "fields": [
                    {"key": "font_names", "label": "图表字体", "type": "font", "level": "fatal", "default": ["宋体"],
                     "alias": ["图表字体", "表内字体"]},
                    {"key": "unit_align", "label": "图表单位对齐方式", "type": "select", "level": "fatal",
                     "options": [["inherit", "同正文"], ["right", "右对齐"]], "alias": ["单位对齐"]},
                    {"key": "caption_font_names", "label": "附表/附图标题字体（同正文）", "type": "font", "level": "fatal",
                     "default": "inherit", "options": [["宋体", "宋体"], ["黑体", "黑体"]], "empty_value": "inherit",
                     "empty_label": "同正文", "alias": ["表题字体", "图题字体"]},
                ],
            },
            "content": {
                "label": "内容检查",
                "fields": [
                    {"key": "no_bidder_name", "label": "不允许出现投标人名称", "type": "check", "level": "normal", "default": True,
                     "alias": ["不允许出现投标人名称", "投标人名称"]},
                    {"key": "check_metadata", "label": "检查文档作者/单位", "type": "check", "level": "normal", "default": True},
                ],
            },
            "other": {
                "label": "其他检查",
                "fields": [
                    {"key": "max_pages", "label": "页数上限", "type": "num", "unit": "页", "level": "normal", "default": 0,
                     "alias": ["不得超过固定页数", "页数上限"]},
                    {"key": "no_comments", "label": "不得出现批注", "type": "check", "level": "info", "default": True},
                ],
            },
        },
    }


def synthetic_catalog() -> SchemeCatalog:
    return build_catalog(synthetic_schema())


# 一段像用户会粘贴的要求：两条格式要求 + 一条匿名要求 + 一句写明后果的话 + 一句对不上目录的话
REQUIREMENT_TEXT = (
    "（1）正文采用宋体小四号字，行距固定值25磅；\n"
    "（2）页边距上下2.5cm，不得出现投标人名称；\n"
    "（3）商务标与技术标分别独立成册；\n"
    "违反第（2）项要求的，否决其投标。"
)


def model_output(**overrides: Any) -> dict[str, Any]:
    """假模型对 ``REQUIREMENT_TEXT`` 的输出：四条检查项 + 一条它自己列的未解析原句。"""
    output: dict[str, Any] = {
        "items": [
            {"group": "正文", "item": "正文字体", "raw": "宋体", "quote": "正文采用宋体小四号字",
             "where": "（1）", "note": None},
            {"group": "正文", "item": "正文字号", "raw": "小四", "quote": "正文采用宋体小四号字",
             "where": "（1）", "note": None},
            {"group": "段落", "item": "行距", "raw": "固定值25磅", "quote": "行距固定值25磅",
             "where": "（1）", "note": None},
            {"group": "页面设置", "item": "页上边距", "raw": "2.5厘米", "quote": "页边距上下2.5cm",
             "where": "（2）", "note": None},
            {"group": "页面设置", "item": "页下边距", "raw": "2.5厘米", "quote": "页边距上下2.5cm",
             "where": "（2）", "note": None},
            {"group": "内容检查", "item": "不允许出现投标人名称", "raw": "是", "quote": "不得出现投标人名称",
             "where": "（2）", "note": None},
        ],
        "unparsed": [
            {"text": "商务标与技术标分别独立成册", "reason": "目录里没有对应的检测项"},
        ],
    }
    output.update(overrides)
    return output


class FakeGenerate:
    """假的模型调用：记下收到的消息，返回预设的内容。"""

    def __init__(self, content: Any):
        self.content = content
        self.messages: list[dict[str, str]] | None = None
        self.calls = 0

    async def __call__(self, messages: list[dict[str, str]]) -> str:
        self.messages = messages
        self.calls += 1
        if isinstance(self.content, Exception):
            raise self.content
        return json.dumps(self.content, ensure_ascii=False) if isinstance(self.content, (dict, list)) else self.content
