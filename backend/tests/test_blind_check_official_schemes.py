"""官方方案库装载（任务 09）：装载口径、未导入的原因、出处、不分等级、按目录缓存的纯读。

样本是一个手拼的小官方方案库（``rules_md/<省>.md`` + ``sources/<省>.json``），检测项目录用任务 05 的
``synthetic_schema``。真实官方方案库只在模块末尾的几个用例里读：核「每一行都有去向」，并证明装载出来的
检查项放进 ``SchemeStartRequest`` 后，过得了发起接口 ``_normalize_items`` 的校验（纯函数，不连库）。

检查项表不写「等级」列（官方方案的检查项不分等级，一律按废标项计）；旧库的四列写法另有一个样本（06-2）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from backend.api import blind_check as blind_check_api
from backend.schemas.blind_check_scheme import SchemeStartRequest
from backend.services import blind_check_official_schemes as m
from backend.services.blind_check_catalog import load_schema
from backend.services.blind_check_rules_md import parse_rules_markdown
from backend.tests import blind_check_scheme_fixtures as scheme_fx

pytestmark = pytest.mark.unit

# 手拼方案库的目录（检测项目录定义文件）
SCHEMA = scheme_fx.synthetic_schema()

# 方案 05-1 的检查项表：17 行、三列（不写等级），覆盖每一种去向（行号从 1 起）
ROWS_05_1 = [
    ("页面设置", "纸张大小", "A4（21×29.7cm）"),  # 1 → 检查项
    ("页面设置", "页上边距", "2.5厘米"),  # 2 → 检查项
    ("页面设置", "下边距", "2.5cm"),  # 3 → 检查项（别名）
    ("正文", "正文字体", "宋体"),  # 4 → 检查项
    ("正文", "正文字号", "小四"),  # 5 → 检查项
    ("段落", "行距", "固定值25磅"),  # 6 → 检查项
    ("内容检查", "不允许出现投标人名称", "是"),  # 7 → 检查项
    ("内容检查", "不允许出现企业标识", "是"),  # 8 → 对不上目录
    ("其他检查", "页数上限", ""),  # 9 → 要求留空
    ("标题", "一级标题字号", "特别大"),  # 10 → 取值无法规范化
    ("目录", "表题对齐方式", "左对齐"),  # 11 → 检查项
    ("目录", "附表/附图标题对齐方式（同正文）", "居中"),  # 12 → 与第 11 行同一检测项、取值不同
    ("目录", "表题对齐方式", "左对齐"),  # 13 → 与第 11 行同一检测项、同一取值
    ("页面设置", "单位对齐方式", "是"),  # 14 → 只对得上旧口径字段
    ("正文", "正文行距", "固定值25磅"),  # 15 → 对不上目录
    ("页面设置", "页上边距", "3厘米"),  # 16 → 与第 2 行同一检测项、取值不同
    ("页面设置", "隐藏项", "是"),  # 17 → 只对得上隐藏字段
]
IMPORTED_ROWS = (1, 2, 3, 4, 5, 6, 7, 11)
REASON_BY_ROW = {8: m.UNMAPPED, 9: m.EMPTY, 10: m.VALUE_GAP, 12: m.CONFLICT, 13: m.DUPLICATE,
                 14: m.LEGACY_ITEM, 15: m.UNMAPPED, 16: m.CONFLICT, 17: m.LEGACY_ITEM}
QUOTES_05_1 = [
    ("第一章 投标人须知 3.7.3", "暗标部分纸张大小为A4（21×29.7cm），页边距上2.5厘米、下2.5cm。"),
    ("第一章 投标人须知 3.7.3", "正文采用宋体小四号字，行距固定值25磅。"),
    ("第三章 评标办法 2.1", "出现投标人名称的，否决其投标。"),
    ("第三章 评标办法 2.1", "有下列情形之一的，作否决投标处理："),
    ("第三章 评标办法 2.2", "页数超过规定上限的，属于一般偏差。"),
]
META_LINE = (
    "来源类别：省级示范文本｜发布机关：甲省住房和城乡建设厅｜文号：甲建〔2026〕1号｜发布日期：2026-01-01"
    "｜施行日期：2026-02-01｜适用范围：甲省房屋建筑和市政工程施工招标｜采集状态：已提取｜采集日期：2026-12-17"
    "｜原文出处：https://example.gov.cn/05-1"
)


def _scheme(scheme_id: str, **overrides) -> dict:
    """一条方案：JSON 元数据 + 只进 md 的 ``rows`` / ``quotes`` / ``meta`` / ``note``。"""
    scheme = {
        "id": scheme_id, "title": f"甲省 关于{scheme_id}的通知", "doc_no": "甲建〔2026〕1号", "issuer": "甲省住房和城乡建设厅",
        "published_on": "2026-01-01", "effective_on": "2026-02-01", "valid_until": "2031-01-31",
        "scope": "甲省房屋建筑和市政工程施工招标", "draft": False, "status": "已提取",
        "source_url": "https://example.gov.cn/05-1", "text_kind": "text", "notes": "网页文字层，无 OCR。",
        "level_basis": [], "unmapped_items": [], "value_gaps": [], "needs_review": [],
        "rows": [], "quotes": [], "meta": META_LINE, "note": "示例方案的录入说明。",
    }
    scheme.update(overrides)
    return scheme


def scheme_05_1() -> dict:
    return _scheme(
        "05-1", rows=ROWS_05_1, quotes=QUOTES_05_1,
        # 原文里写明后果的句子：只给界面展示，等级不从它来
        level_basis=[
            {"level": "废标项", "quote": "有下列情形之一的，作否决投标处理：", "where": "第三章 评标办法 2.1"},
            {"level": "废标项", "quote": "出现投标人名称的，否决其投标。", "where": "第三章 评标办法 2.1"},
            {"level": "一般项", "quote": "页数超过规定上限的，属于一般偏差。", "where": "第三章 评标办法 2.2"},
        ],
        unmapped_items=[
            {"group": "内容检查", "label": "不允许出现企业标识", "value": "是", "reason": "目录没有企业标识类检测项"},
            {"group": "目录", "label": "附表/附图标题对齐方式（同正文）", "value": "居中", "reason": "与「表题对齐方式」是同一检测项"},
            {"group": "正文", "label": "正文行距", "value": "固定值25磅", "reason": "目录里没有这个叫法"},
            {"group": "页面设置", "label": "页上边距", "value": "3厘米", "reason": "与第 2 行是同一检测项"},
        ],
        value_gaps=[{"item": "标题 | 一级标题字号", "value": "特别大", "problem": "无法识别的字号"}],
        needs_review=[{"what": "等级口径", "detail": "示例：需人工确认", "where": "05-1"}],
    )


def province_甲() -> dict:
    """甲省（序号 5）：05-1 可选；05-2 采集状态不可用；05-3 只有一行、对不上目录。"""
    return {
        "province": "甲", "seq": 5, "collected_at": "2026-12-17", "overall_status": "已提取",
        "unresolved": [{"what_is_missing": "示范文本附件", "problem": "HTTP 403", "url": "", "tried": []}],
        "schemes": [
            scheme_05_1(),
            _scheme("05-2", status="仅政策要求", meta=META_LINE.replace("采集状态：已提取", "采集状态：仅政策要求")),
            _scheme(
                "05-3", status="部分提取", rows=[("内容检查", "不允许出现企业标识", "是")],
                unmapped_items=[{"group": "内容检查", "label": "不允许出现企业标识", "value": "是", "reason": "目录没有企业标识类检测项"}],
            ),
        ],
    }


def province_乙() -> dict:
    """乙省（序号 6）：06-1 可选；06-2 是地市文件、征求意见稿、OCR 来源，检查项表是旧库的四列写法（第四列留空或写「废标项」）。"""
    return {
        "province": "乙", "seq": 6, "collected_at": "2026-12-17", "overall_status": "已提取", "unresolved": [],
        "schemes": [
            _scheme("06-1", title="乙省 暗标评审办法", doc_no="乙建〔2026〕2号", issuer="乙省住房和城乡建设厅",
                    scope="乙省依法必须招标的工程建设项目", source_url="https://example.gov.cn/06-1",
                    rows=[("页面设置", "纸张大小", "A3"), ("内容检查", "检查文档作者/单位", "是")]),
            _scheme(
                "06-2", title="乙省 某市暗标评审实施细则（征求意见稿）", draft=True, status="部分提取",
                doc_no="乙市建〔2026〕9号", issuer="乙市住房和城乡建设局", scope="乙市房屋建筑和市政工程施工招标",
                source_url="https://example.gov.cn/06-2", text_kind="ocr",
                meta=META_LINE.replace("来源类别：省级示范文本", "来源类别：市级文件（试点）").replace("采集状态：已提取", "采集状态：部分提取"),
                    rows=[("其他检查", "页数上限", "200页", "废标项"), ("其他检查", "不得出现批注", "是", "废标项")],
                quotes=[("第二章 2.3", "鼓励投标人精简篇幅，一般不超过200页。")],
                level_basis=[{"level": "信息", "quote": "鼓励投标人精简篇幅，一般不超过200页。", "where": "第二章 2.3"}],
            ),
        ],
    }


# ---------------------------------------------------------------------------
# 把手拼的省写成一个真的方案库目录
# ---------------------------------------------------------------------------

MD_ONLY = ("rows", "quotes", "meta", "note")


def write_province(root: Path, data: dict) -> None:
    """一个省的 ``rules_md/<省>.md`` 与 ``sources/<省>.json``。

    检查项表的行是 (分组, 检测项, 要求) 三元组，或带「等级」的四元组（旧库的写法）。一条方案的行全是三元组就写成三列表
    （表头 ``| 分组 | 检测项 | 要求 |``）；有带等级的行才写四列表。
    """
    (root / "rules_md").mkdir(parents=True, exist_ok=True)
    (root / "sources").mkdir(parents=True, exist_ok=True)
    lines = [f"# {data['province']}", ""]
    for scheme in data["schemes"]:
        rows = [(group, label, value, rest[0] if rest else "") for group, label, value, *rest in scheme["rows"]]
        four_columns = any(row[3] for row in rows)
        lines += [
            f"## {scheme['id']} {scheme['title']}", "", f"- 核对：{scheme['meta']}", "- 附件：无",
            f"**录入说明**：{scheme['note']}", "",
            "| 分组 | 检测项 | 要求 | 等级 |" if four_columns else "| 分组 | 检测项 | 要求 |",
            "|---|---|---|---|" if four_columns else "|---|---|---|",
        ]
        lines += [f"| {group} | {label} | {value} | {level} |" if four_columns else f"| {group} | {label} | {value} |" for group, label, value, level in rows]
        lines += ["", "**招标原文**", ""]
        lines += [f"> 【{where}】{text}" for where, text in scheme["quotes"]]
        lines.append("")
    (root / "rules_md" / f"{data['province']}.md").write_text("\n".join(lines), encoding="utf-8")
    meta = {key: value for key, value in data.items() if key != "schemes"}
    meta["schemes"] = [
        {**{key: value for key, value in scheme.items() if key not in MD_ONLY}, "item_count": len(scheme["rows"])}
        for scheme in data["schemes"]
    ]
    (root / "sources" / f"{data['province']}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")


def write_library(root: Path, *provinces: dict) -> Path:
    for data in provinces:
        write_province(root, data)
    return root


def rewrite_json(root: Path, name: str, **changes) -> None:
    """改写一个省的 JSON（只动给到的顶层键；``schemes`` 要整个给）。"""
    path = root / "sources" / f"{name}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(changes)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


@pytest.fixture(scope="module")
def library(tmp_path_factory: pytest.TempPathFactory) -> m.OfficialSchemeLibrary:
    root = write_library(tmp_path_factory.mktemp("official-library"), province_甲(), province_乙())
    return m.build_library(root, SCHEMA)


# ---------------------------------------------------------------------------
# 装载口径：哪些方案可选；表内每一行都有去向
# ---------------------------------------------------------------------------


def test_only_schemes_with_a_usable_status_and_an_importable_item_are_loaded(library):
    assert [scheme.id for scheme in library.schemes] == ["05-1", "06-1", "06-2"]
    assert [scheme.province for scheme in library.schemes] == ["甲", "乙", "乙"]
    assert library.get("05-1") is library.schemes[0]
    assert library.get(" 05-1 ") is library.schemes[0]  # 不计首尾空白
    assert library.get("99-9") is None and library.get(None) is None


def test_schemes_without_a_usable_status_or_without_importable_items_are_excluded_with_reasons(library):
    assert [(entry.id, entry.status, entry.row_count) for entry in library.excluded] == [
        ("05-2", "仅政策要求", 0), ("05-3", "部分提取", 1),
    ]
    assert library.excluded[0].reasons[0] == "采集状态为「仅政策要求」"
    # 状态可用、但唯一的一行对不上目录：也算排除，原因里写明未导入的那一行去了哪
    assert library.excluded[1].reasons == ("没有可导入的检查项（未导入 1 行：对不上检测项目录 1 行）",)


def test_every_table_row_is_either_an_item_or_listed_as_skipped(library):
    scheme = library.get("05-1")
    assert scheme.row_count == len(ROWS_05_1) == scheme.import_count + scheme.skipped_count
    item_rows = sorted(item.row for item in scheme.items)
    skipped_rows = sorted(row.row for row in scheme.skipped)
    assert item_rows == list(IMPORTED_ROWS)
    assert skipped_rows == sorted(REASON_BY_ROW)
    # 两边不重叠、合起来正好是表里的每一行
    assert not set(item_rows) & set(skipped_rows)
    assert sorted(item_rows + skipped_rows) == list(range(1, len(ROWS_05_1) + 1))
    for scheme in library.schemes:
        assert scheme.row_count == scheme.import_count + scheme.skipped_count


def test_items_keep_the_table_text_and_the_machine_value(library):
    scheme = library.get("05-1")
    by_row = {item.row: item for item in scheme.items}
    assert [(by_row[row].check.raw, by_row[row].check.value) for row in (1, 2, 3, 5, 6, 7, 11)] == [
        ("A4（21×29.7cm）", "A4"), ("2.5厘米", 2.5), ("2.5cm", 2.5), ("小四", 24), ("固定值25磅", {"rule": "exact", "pt": 25.0}),
        ("是", True), ("左对齐", "left"),
    ]
    # 「检测项」写的是别名时，检查项用的是检测项目录里的正式名字与 key
    assert (by_row[3].check.group_key, by_row[3].check.item_key, by_row[3].check.label) == ("pagesetup", "margin_bottom_cm", "页下边距")
    assert (by_row[11].check.group_key, by_row[11].check.item_key, by_row[11].check.label) == ("toc", "caption_align", "附表/附图标题对齐方式（同正文）")
    assert all(item.check.enabled and item.check.source.kind == "official" and item.check.source.scheme_id == "05-1" for item in scheme.items)


def test_items_are_never_graded_and_always_count_as_fatal(library):
    """官方方案的检查项不分等级：每一条都是废标项，不看检测项目录的默认等级、不看原文写没写后果。"""
    for scheme in library.schemes:
        for item in scheme.items:
            check = item.check
            # 没有备注、出处里没有等级依据；来源记 scheme（官方方案的统一口径），既不是原文写明也不是目录默认
            assert (check.level, check.level_source, check.note) == ("fatal", "scheme", None), (scheme.id, item.row)
            assert not hasattr(check.source, "level_basis")
        assert not hasattr(scheme, "default_level_count")
    # 目录默认等级不是废标项的检测项（页上边距 / 正文字号默认是一般项）也按废标项计
    catalog = scheme_fx.synthetic_catalog()
    by_row = {item.row: item.check for item in library.get("05-1").items}
    assert catalog.get("pagesetup", "margin_top_cm").default_level != "fatal"
    assert (by_row[2].level, by_row[5].level) == ("fatal", "fatal")
    # 不分等级是装载的口径，不是哪条方案的特殊处理：三列表（05-1）与旧库的四列表（06-2）一样
    assert [item.check.level for item in library.get("06-2").items] == ["fatal", "fatal"]


def test_skipped_rows_carry_a_reason_and_a_readable_detail(library):
    skipped = {row.row: row for row in library.get("05-1").skipped}
    assert {row: skipped[row].reason for row in skipped} == REASON_BY_ROW
    for row in skipped.values():
        assert row.reason in m.REASON_LABELS and row.detail
    # 对不上目录 / 取值无法规范化：带上采集时在 JSON 里登记的说明
    assert "目录没有企业标识类检测项" in skipped[8].detail
    assert "无法识别的字号" in skipped[10].detail and "无法规范化" in skipped[10].detail
    # 同一检测项两行取值不同：指出与第几行冲突、只留了先出现的那一行
    assert "与第 11 行" in skipped[12].detail and "表题对齐方式｜左对齐" in skipped[12].detail
    assert "与第 2 行" in skipped[16].detail
    assert "与第 11 行是同一检测项、同一取值" in skipped[13].detail
    # 只对得上旧口径 / 隐藏字段的行
    assert "旧口径项" in skipped[14].detail and "隐藏项" in skipped[17].detail
    assert skipped[9].value == ""


def test_a_legacy_four_column_table_only_accepts_fatal_or_blank_as_the_level(tmp_path):
    """旧库的四列写法：第四列写「废标项」照常导入（一样按废标项计）；写别的（未明确 / 一般项 / 信息 / 关闭……）不导入。"""
    data = province_乙()
    data["schemes"][1]["rows"] = [
        ("其他检查", "页数上限", "200页", "废标项"),
        ("其他检查", "不得出现批注", "是", "废标项"),
        ("正文", "正文字体", "宋体", "一般项"),
        ("正文", "正文字号", "小四", "未明确"),
        ("段落", "行距", "固定值25磅", "关闭"),
        ("标题", "一级标题字体", "宋体", "严重"),
    ]
    scheme = m.build_library(write_library(tmp_path, data), SCHEMA).get("06-2")
    assert [(item.row, item.check.level, item.check.level_source) for item in scheme.items] == [(1, "fatal", "scheme"), (2, "fatal", "scheme")]
    skipped = {row.row: row for row in scheme.skipped}
    assert {row: skipped[row].reason for row in skipped} == {3: m.BAD_LEVEL, 4: m.BAD_LEVEL, 5: m.BAD_LEVEL, 6: m.BAD_LEVEL}
    for row in skipped.values():
        assert "官方方案的检查项不分等级" in row.detail and "「等级」列不写即可" in row.detail
    assert [skipped[row].level for row in sorted(skipped)] == ["一般项", "未明确", "关闭", "严重"] and "「未明确」" in skipped[4].detail
    # 「关闭」不再是等级的一种（不作要求的要求不进表，或写成「不允许……：否」）：没有这一种未导入原因
    assert "off" not in m.REASON_LABELS
    assert scheme.row_count == 6 == scheme.import_count + scheme.skipped_count


def test_a_blank_level_in_a_legacy_four_column_table_is_just_an_ungraded_row(tmp_path):
    """四列表（旧库写法）里「等级」留空 = 没写等级：照常导入，一样按废标项计（少一列的坏行仍解析失败，见解析器的测试）。"""
    data = province_乙()
    data["schemes"][1]["rows"][1] = ("其他检查", "不得出现批注", "是", "")
    scheme = m.build_library(write_library(tmp_path, data), SCHEMA).get("06-2")
    assert [(item.check.level, item.check.level_source) for item in scheme.items] == [("fatal", "scheme")] * 2 and not scheme.skipped


def test_more_importable_items_than_one_check_accepts_are_left_out_with_the_limit_reason(tmp_path):
    root = write_library(tmp_path, province_甲())
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(m, "MAX_ITEMS", 3)
        scheme = m.build_library(root, SCHEMA).get("05-1")
    assert [item.row for item in scheme.items] == [1, 2, 3]
    limited = [row for row in scheme.skipped if row.reason == m.LIMIT]
    assert sorted(row.row for row in limited) == [4, 5, 6, 7, 11]
    assert scheme.row_count == scheme.import_count + scheme.skipped_count


def test_the_registered_reason_is_still_attached_when_the_table_text_differs_from_the_registration(tmp_path):
    """md 表的「要求」在 JSON 登记之后被改写：说明里仍带上采集时登记的原因（按「分组 + 检测项」找）。"""
    root = write_library(tmp_path, province_甲())
    reworded = province_甲()
    reworded["schemes"][0]["unmapped_items"][2]["value"] = "固定值 25 磅"  # 表里写的是「固定值25磅」
    write_province(root, reworded)
    skipped = {row.row: row for row in m.build_library(root, SCHEMA).get("05-1").skipped}
    assert skipped[15].reason == m.UNMAPPED and "目录里没有这个叫法" in skipped[15].detail


# ---------------------------------------------------------------------------
# 原文里写明后果的句子（只给界面展示）与出处
# ---------------------------------------------------------------------------


def test_registered_consequences_are_kept_for_display_only(library):
    """JSON ``level_basis`` 原样给界面展示（含原文规定的「一般项」）；检查项的等级不从这里来，逐项没有等级依据。"""
    first = library.get("05-1")
    assert [(basis.level, basis.where) for basis in first.level_basis] == [
        ("废标项", "第三章 评标办法 2.1"), ("废标项", "第三章 评标办法 2.1"), ("一般项", "第三章 评标办法 2.2"),
    ]
    assert all(not hasattr(item.check.source, "level_basis") for item in first.items)
    # 原文没写后果的方案：一条都没登记，照样装载、照样是废标项
    second = library.get("06-1")
    assert second.level_basis == () and [item.check.level for item in second.items] == ["fatal", "fatal"]


def test_quote_and_where_come_from_the_source_lines(library):
    by_row = {item.row: item for item in library.get("05-1").items}
    # 取值在原文里只出现一处：出处是那一条引文（整条）和它的位置标注
    assert (by_row[1].check.source.quote, by_row[1].check.source.where, by_row[1].quote_match) == (
        QUOTES_05_1[0][1], "第一章 投标人须知 3.7.3", m.QUOTE_LINE,
    )
    # 开关项没有取值可对：靠检测项的名字在原文里找
    assert (by_row[7].check.source.quote, by_row[7].check.source.where) == (QUOTES_05_1[2][1], "第三章 评标办法 2.1")
    assert (by_row[4].check.source.quote, by_row[5].check.source.quote, by_row[6].check.source.quote) == (QUOTES_05_1[1][1],) * 3


def test_quote_is_narrowed_to_the_clause_when_the_line_is_long_and_the_value_sits_in_one_clause(library):
    entry = scheme_fx.synthetic_catalog().get("pagesetup", "margin_top_cm")
    long_line = m.QuoteLine(
        "第一章 3.7.3",
        "施工组织设计采用宋体小四号字，页边距上2.5厘米、下2.5厘米、左2.5厘米、右2.5厘米，行距固定值25磅，页码位于页脚居中。",
    )
    quote, where, how = m.locate_quote("2.5厘米", entry, (long_line,))
    assert (quote, where, how) == ("页边距上2.5厘米、下2.5厘米、左2.5厘米、右2.5厘米", "第一章 3.7.3", m.QUOTE_SEGMENT)
    assert quote in long_line.text  # 仍是原文里连续的一段


def test_no_quote_is_made_up_when_nothing_matches(library):
    entry = scheme_fx.synthetic_catalog().get("pagesetup", "margin_top_cm")
    unrelated = m.QuoteLine("第二章 2.1", "评标委员会应当依据招标文件规定的评标标准进行评审。")
    assert m.locate_quote("A3", entry, (unrelated,)) == (None, None, m.QUOTE_NONE)
    assert m.locate_quote("2.5厘米", entry, ()) == (None, None, m.QUOTE_NONE)
    # 行尾的〔注：…〕是采集时的说明，不算原文
    parsed = m.parse_quote_lines("## 05-9 甲省 某文件\n\n**招标原文**\n\n> 【第三章 2.1】不得出现投标人名称。〔注：出自扫描件〕\n")
    assert parsed["05-9 甲省 某文件"] == (m.QuoteLine(where="第三章 2.1", text="不得出现投标人名称。"),)


# ---------------------------------------------------------------------------
# 元数据、省份、筛选
# ---------------------------------------------------------------------------


def test_scheme_metadata_comes_from_the_json_and_the_markdown(library):
    scheme = library.get("06-2")
    assert (scheme.id, scheme.province, scheme.seq, scheme.title, scheme.name) == (
        "06-2", "乙", 6, "乙省 某市暗标评审实施细则（征求意见稿）", "乙省 某市暗标评审实施细则（征求意见稿）",
    )
    assert (scheme.doc_no, scheme.issuer, scheme.published_on, scheme.effective_on, scheme.valid_until) == (
        "乙市建〔2026〕9号", "乙市住房和城乡建设局", "2026-01-01", "2026-02-01", "2031-01-31",
    )
    assert (scheme.scope, scheme.draft, scheme.status, scheme.source_url, scheme.collected_at, scheme.text_kind) == (
        "乙市房屋建筑和市政工程施工招标", True, "部分提取", "https://example.gov.cn/06-2", "2026-12-17", "ocr",
    )
    # 地市文件（来源类别以「市级」开头）、征求意见稿、OCR 来源：界面要标注的三样
    assert (scheme.source_kind, scheme.is_city, scheme.ocr_sourced) == ("市级文件（试点）", True, True)
    assert scheme.entry_note == "示例方案的录入说明。" and scheme.notes == "网页文字层，无 OCR。"
    assert [(basis.level, basis.quote, basis.where) for basis in scheme.level_basis] == [("信息", "鼓励投标人精简篇幅，一般不超过200页。", "第二章 2.3")]
    assert scheme.quotes == (m.QuoteLine(where="第二章 2.3", text="鼓励投标人精简篇幅，一般不超过200页。"),)
    assert scheme.needs_review == () and scheme.missing_files == ()

    first = library.get("05-1")
    assert first.name == "甲省 关于05-1的通知" and not (first.draft or first.is_city or first.ocr_sourced)
    assert first.source_kind == "省级示范文本" and first.status == "已提取"
    assert first.needs_review == (m.ReviewNote(what="等级口径", detail="示例：需人工确认"),)
    assert first.missing_files == (m.MissingFile(what="示范文本附件", problem="HTTP 403"),)
    assert m.scheme_name("乙", "某市实施细则") == "乙 某市实施细则"  # 标题不带省名时补上


def test_provinces_only_list_those_with_a_selectable_scheme(library):
    assert [(entry.province, entry.seq, entry.scheme_count, entry.status, entry.import_count) for entry in library.provinces] == [
        ("甲", 5, 1, "已提取", 8), ("乙", 6, 2, "已提取", 4),
    ]


def test_listing_filters_by_exact_province_and_by_keyword_over_title_doc_no_issuer_and_scope(library):
    ids = lambda **query: [scheme.id for scheme in library.list_schemes(**query)]  # noqa: E731
    assert ids() == ["05-1", "06-1", "06-2"]
    assert ids(province="甲") == ["05-1"] and ids(province=" 乙 ") == ["06-1", "06-2"]
    assert ids(province="丙") == []  # 没有可选方案的省：空列表
    assert ids(province="", keyword="") == ["05-1", "06-1", "06-2"]  # 空筛选 = 不筛
    assert ids(keyword="乙建〔2026〕2号") == ["06-1"] and ids(keyword="乙建[2026]2号") == ["06-1"]  # 文号；标点、全半角不分
    assert ids(keyword="征求意见稿") == ["06-2"]  # 标题
    assert ids(keyword="乙市住房和城乡建设局") == ["06-2", "06-1"]  # 发布机关；06-1 的「乙省住房和城乡建设厅」差两个字，算近似命中排在后面
    assert ids(keyword="乙市房屋建筑") == ["06-2"]  # 适用范围
    assert ids(keyword="不存在的关键字") == []  # 关键字无结果
    assert ids(province="乙", keyword="征求意见稿") == ["06-2"] and ids(province="甲", keyword="征求意见稿") == []


def province_丙() -> dict:
    """丙省（序号 7）：市县方案的第二轮写法——JSON 多 xlsx_row / admin_level / region，顶层多一个代码不读的 not_built。

    07-1 市级、07-2 区县级、07-3 单项目公告、07-4 写了行政层级「省级」的省级方案、07-5 两个字段带首尾空白；
    五条的来源类别都是「省级专门文件」（单看来源类别认不出市县）。
    """
    city_meta = META_LINE.replace("来源类别：省级示范文本", "来源类别：省级专门文件")
    rows = [("页面设置", "纸张大小", "A4"), ("正文", "正文字体", "宋体")]
    return {
        "province": "丙", "seq": 7, "collected_at": "2026-12-19", "overall_status": "部分提取",
        "unresolved": [], "not_built": [{"xlsx_row": 48, "reason": "正文取不到，未建方案"}],
        "schemes": [
            _scheme(
                "07-1", title="丙省 某市房屋建筑和市政工程施工招标评标办法", xlsx_row=47, admin_level="市级",
                region="丙省某市", doc_no="某市建〔2026〕3号", issuer="某市住房和城乡建设局", scope="某市房屋建筑和市政工程施工招标",
                rows=rows, meta=city_meta,
            ),
            _scheme(
                "07-2", title="丙省 某区暗标评审细则", xlsx_row=52, issuer="某区住房和城乡建设局",
                admin_level="区县级", region="丙省某市某区", rows=[("页面设置", "纸张大小", "A4")], meta=city_meta,
            ),
            _scheme(
                "07-3", title="丙省 某医院改造项目暗标评审要求", xlsx_row=60, admin_level="项目层面", region="丙省某市",
                issuer="某医院", scope="某医院改造项目", rows=[("正文", "正文字体", "宋体")], meta=city_meta,
            ),
            _scheme(
                "07-4", title="丙省 暗标评审办法", xlsx_row=None, admin_level="省级", region=None,
                rows=rows, meta=city_meta,
            ),
            _scheme(
                "07-5", title="丙省 某县招标文件示范文本", xlsx_row=61, admin_level=" 区县级 ", region=" 丙省某市某县 ",
                issuer="某县住房和城乡建设局", rows=rows, meta=city_meta,
            ),
        ],
    }


CITY_LIBRARY_ROWS = (("07-1", "市级", "丙省某市", True, False), ("07-2", "区县级", "丙省某市某区", True, False),
                     ("07-3", "项目层面", "丙省某市", True, True), ("07-4", "省级", "", False, False),
                     ("07-5", "区县级", "丙省某市某县", True, False))


@pytest.fixture
def city_library(tmp_path) -> m.OfficialSchemeLibrary:
    return m.build_library(write_library(tmp_path, province_甲(), province_丙()), SCHEMA)


def test_city_and_district_schemes_read_admin_level_and_region_from_the_json(city_library):
    """带 xlsx_row / admin_level / region 的方案：层级与地区读出来，按层级算作市县文件。"""
    assert [scheme.id for scheme in city_library.schemes] == ["05-1", "07-1", "07-2", "07-3", "07-4", "07-5"]
    for scheme in city_library.schemes:
        if scheme.id == "05-1":
            continue
        expected = next(row for row in CITY_LIBRARY_ROWS if row[0] == scheme.id)
        assert (scheme.admin_level, scheme.region, scheme.is_city, scheme.is_project) == expected[1:], scheme.id
    # 首轮写法里没有 xlsx_row：装载结果里不保留它（只进 JSON，供采集侧对账）
    city, project = city_library.get("07-1"), city_library.get("07-3")
    assert (city.source_kind, city.province, city.seq) == ("省级专门文件", "丙", 7)  # 来源类别看不出市县，靠 admin_level
    assert project.is_city and project.is_project and not city.is_project
    # 行政层级「省级」的不算市县文件；字段缺失 / null / 只带空白都是空串
    provincial = city_library.get("07-4")
    assert (provincial.admin_level, provincial.region, provincial.is_city, provincial.is_project) == ("省级", "", False, False)
    assert not hasattr(city, "xlsx_row")


def test_missing_or_null_admin_level_and_region_are_empty_strings(tmp_path):
    blank = province_丙()
    for scheme in blank["schemes"]:
        if scheme["id"] in ("07-1", "07-3"):  # 字段整个没有
            for key in ("xlsx_row", "admin_level", "region"):
                scheme.pop(key, None)
        else:  # 写成 null
            scheme.update(xlsx_row=None, admin_level=None, region=None)
    library = m.build_library(write_library(tmp_path, blank), SCHEMA)
    for scheme in library.schemes:
        assert (scheme.admin_level, scheme.region, scheme.is_city, scheme.is_project) == ("", "", False, False), scheme.id


def test_admin_level_needs_one_of_the_three_city_values_to_count_as_a_city_scheme(tmp_path):
    """国家级 / 省级 / 认不出的层级都不算市县；市级 / 区县级 / 项目层面才算。"""
    levels = ["国家级", "省级", "地市", "市级", "区县级", "项目层面"]
    data = province_丙()
    data["schemes"] = [
        _scheme(f"07-{index}", admin_level=level, region="丙省某市", rows=[("页面设置", "纸张大小", "A4")],
                meta=META_LINE.replace("来源类别：省级示范文本", "来源类别：省级专门文件"))
        for index, level in enumerate(levels, start=1)
    ]
    library = m.build_library(write_library(tmp_path, data), SCHEMA)
    assert [scheme.is_city for scheme in library.schemes] == [False, False, False, True, True, True]
    assert [scheme.is_project for scheme in library.schemes] == [False] * 5 + [True]


def test_first_round_provincial_schemes_keep_empty_admin_level_and_region(library, tmp_path):
    """首轮写法（没有这三个字段、来源类别「省级专门文件」这类）：层级与地区是空串，不算市县、不算单项目。"""
    for scheme in library.schemes:
        assert scheme.admin_level == "" and scheme.region == "" and scheme.is_project is False
    # 06-2 只凭来源类别「市级文件（试点）」算地市文件，口径不变
    assert [scheme.is_city for scheme in library.schemes] == [False, False, True]
    # 来源类别是「省级专门文件」、JSON 里没有 xlsx_row / admin_level / region：与改动前一样
    plain = province_甲()
    plain["schemes"][0]["meta"] = META_LINE.replace("来源类别：省级示范文本", "来源类别：省级专门文件")
    first = m.build_library(write_library(tmp_path, plain), SCHEMA).get("05-1")
    assert first.source_kind == "省级专门文件"
    assert (first.admin_level, first.region, first.is_city, first.is_project) == ("", "", False, False)


def test_search_ranks_by_relevance_and_reports_how_each_scheme_matched(library):
    found = library.search(keyword="乙建〔2026〕2号")
    assert [scheme.id for scheme in found.schemes] == ["06-1"] and found.mode == "exact"
    # 文号被括号切成三段，三段都亮；标题里没有
    assert found.highlights == {"06-1": {"doc_no": ((0, 2), (3, 7), (8, 10))}}
    # 没有关键字：原顺序、没有高亮
    plain = library.search()
    assert [scheme.id for scheme in plain.schemes] == ["05-1", "06-1", "06-2"] and plain.highlights == {}
    # 错字算近似命中（06-1 差「发」一个字，06-2 差两个字、排在后面）；标题里亮出对上的那一段
    typo = library.search(keyword="乙省暗标评审办发")
    assert typo.mode == "fuzzy" and [scheme.id for scheme in typo.schemes] == ["06-1", "06-2"]
    assert typo.highlights["06-1"]["title"] == ((0, 9),)  # 「乙省」与「暗标评审办法」之间的空格一并亮出
    # 多个词：对不上全部词时回落到部分命中
    partial = library.search(province="甲", keyword="甲建 暗标评审")
    assert partial.mode == "exact" and partial.schemes == ()  # 「甲建」对上的占了全部（一条），不算有区分度
    # 多个词可以各在不同字段里对上
    both = library.search(keyword="乙市 征求意见")
    assert both.mode == "exact" and [scheme.id for scheme in both.schemes] == ["06-2"]
    # 有一个词哪个方案都没有：回落到对上了「乙市」的（只对上一条，算有区分度）
    fallback = library.search(keyword="乙市 水利")
    assert fallback.mode == "partial" and [scheme.id for scheme in fallback.schemes] == ["06-2"]
    assert fallback.highlights["06-2"]["issuer"] == ((0, 2),)
    # 按省筛选之后再检索
    assert [scheme.id for scheme in library.search(province="乙", keyword="乙省").schemes] == ["06-1", "06-2"]


def test_listing_matches_the_region_as_well(city_library):
    ids = lambda **query: [scheme.id for scheme in city_library.list_schemes(**query)]  # noqa: E731
    assert ids(keyword="某区") == ["07-2"]  # 地区「丙省某市某区」只在 region 里出现
    assert ids(keyword="丙省某市") == ["07-1", "07-2", "07-3", "07-5"]
    assert ids(keyword=" 丙省 某市 ") == ["07-1", "07-2", "07-3", "07-5"]  # 不计空白
    assert ids(province="丙", keyword="某市") == ["07-1", "07-2", "07-3", "07-5"] and ids(province="甲", keyword="某市") == []
    assert ids(keyword="潮州") == []


def test_scheme_ids_must_be_unique_across_the_library(tmp_path):
    twin = {**province_甲(), "province": "丁"}  # 另一个省文件用了同一个省份序号与方案 id
    root = write_library(tmp_path, province_甲(), twin)
    with pytest.raises(m.OfficialSchemeLibraryError, match="全库唯一.*05-1"):
        m.build_library(root, SCHEMA)


# ---------------------------------------------------------------------------
# 库写坏了：直接报错，不带病装载
# ---------------------------------------------------------------------------


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return write_library(tmp_path, province_甲())


def _bump_mtime(path: Path) -> None:
    """把修改时间往后拨一秒（文件系统的时间戳粒度不一，不靠「刚写过」）。"""
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))


def test_a_missing_library_directory_is_an_error(root):
    with pytest.raises(m.OfficialSchemeLibraryError, match="官方方案库目录不存在"):
        m.build_library(root / "nowhere", SCHEMA)


def test_a_scheme_in_the_markdown_without_json_metadata_is_an_error(root):
    path = root / "rules_md" / "甲.md"
    extra = "\n## 05-9 甲省 多出来的一条\n\n| 分组 | 检测项 | 要求 |\n|---|---|---|\n| 页面设置 | 纸张大小 | A4 |\n"
    path.write_text(path.read_text(encoding="utf-8") + extra, encoding="utf-8")
    with pytest.raises(m.OfficialSchemeLibraryError, match="方案 05-9 在 sources JSON 里没有"):
        m.build_library(root, SCHEMA)


def test_a_scheme_in_the_json_without_a_markdown_table_is_an_error(root):
    path = root / "sources" / "甲.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["schemes"].append({**{key: value for key, value in _scheme("05-9").items() if key not in MD_ONLY}, "item_count": 0})
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(m.OfficialSchemeLibraryError, match="方案 05-9 在 rules_md/甲.md 里没有"):
        m.build_library(root, SCHEMA)


def test_item_count_must_match_the_table_and_every_row_must_parse(root):
    path = root / "sources" / "甲.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["schemes"][0]["item_count"] = len(ROWS_05_1) - 1
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(m.OfficialSchemeLibraryError, match="05-1 的 item_count 是 16，md 表里是 17 行"):
        m.build_library(root, SCHEMA)

    data["schemes"][0]["item_count"] = len(ROWS_05_1)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    md = root / "rules_md" / "甲.md"
    md.write_text(md.read_text(encoding="utf-8").replace("| 页面设置 | 纸张大小 | A4（21×29.7cm） |", "| 页面设置 | 纸张大小 A4（21×29.7cm） |"), encoding="utf-8")
    with pytest.raises(m.OfficialSchemeLibraryError, match="方案 05-1 的检查项表有 1 行解析不出来"):
        m.build_library(root, SCHEMA)


def test_broken_json_or_a_missing_sources_file_is_an_error(root):
    path = root / "sources" / "甲.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(m.OfficialSchemeLibraryError, match="sources/甲.json 读不出合法 JSON"):
        m.build_library(root, SCHEMA)
    path.unlink()
    with pytest.raises(m.OfficialSchemeLibraryError, match="sources/甲.json 读不出合法 JSON"):
        m.build_library(root, SCHEMA)


def test_province_and_sequence_must_agree_between_the_two_files(root):
    rewrite_json(root, "甲", seq=7)
    with pytest.raises(m.OfficialSchemeLibraryError, match="省份序号与 sources JSON 的 seq（7）不一致"):
        m.build_library(root, SCHEMA)
    rewrite_json(root, "甲", seq=5, province="戊")
    with pytest.raises(m.OfficialSchemeLibraryError, match="province 是「戊」"):
        m.build_library(root, SCHEMA)


def test_a_broken_catalog_is_an_error(root):
    with pytest.raises(m.OfficialSchemeLibraryError, match="检测项目录写坏了"):
        m.build_library(root, {"rule_schema": {"pagesetup": {"label": "页面设置", "fields": [{"key": "paper"}]}}})


# ---------------------------------------------------------------------------
# 缓存：目录里有文件变了才重新装载；读不出来不缓存
# ---------------------------------------------------------------------------


@pytest.fixture
def schema_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("official-schema") / "schema.json"
    path.write_text(json.dumps(SCHEMA, ensure_ascii=False), encoding="utf-8")
    return path


def test_the_library_is_reloaded_only_when_a_file_in_the_directory_changes(tmp_path, schema_path):
    m.clear_cache()
    root = write_library(tmp_path, province_甲())
    first = m.load_library(root, schema_path=schema_path)
    assert m.load_library(root, schema_path=schema_path) is first  # 什么都没变：不重新解析

    write_province(root, province_乙())  # 多了一个省的文件
    second = m.load_library(root, schema_path=schema_path)
    assert second is not first and [scheme.id for scheme in second.schemes] == ["05-1", "06-1", "06-2"]

    _bump_mtime(root / "rules_md" / "甲.md")  # 已有文件被改写
    assert m.load_library(root, schema_path=schema_path) is not second

    _bump_mtime(schema_path)  # 检测项目录定义变了也算
    assert m.load_library(root, schema_path=schema_path).directory == root
    m.clear_cache()


def test_a_missing_or_broken_library_is_not_cached_and_recovers_once_fixed(tmp_path, schema_path):
    m.clear_cache()
    root = tmp_path / "library"
    with pytest.raises(m.OfficialSchemeLibraryError, match="目录不存在"):
        m.load_library(root, schema_path=schema_path)
    write_library(root, province_甲())  # 文件补上了：下一次读取就恢复
    fixed = m.load_library(root, schema_path=schema_path)
    assert [scheme.id for scheme in fixed.schemes] == ["05-1"]

    (root / "sources" / "甲.json").write_text("{", encoding="utf-8")
    with pytest.raises(m.OfficialSchemeLibraryError, match="合法 JSON"):
        m.load_library(root, schema_path=schema_path)
    write_province(root, province_甲())
    assert m.load_library(root, schema_path=schema_path) is not fixed
    m.clear_cache()


# ---------------------------------------------------------------------------
# 真实官方方案库：每一行都有去向；装载出来的检查项过得了发起接口的校验
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def real_library() -> m.OfficialSchemeLibrary:
    if not (m.LIBRARY_DIR / "rules_md").is_dir():
        pytest.skip("本机没有官方方案库目录")
    return m.load_library()


def test_real_library_accounts_for_every_row_of_every_scheme_in_the_sources(real_library):
    source_files = sorted((m.LIBRARY_DIR / "sources").glob("*.json"))
    assert source_files, "官方方案库 sources 目录是空的"
    everything = [json.loads(path.read_text(encoding="utf-8")) for path in source_files]
    all_ids = [scheme["id"] for data in everything for scheme in data["schemes"]]
    all_rows = sum(scheme["item_count"] for data in everything for scheme in data["schemes"])
    # 库里的每条方案要么可选、要么被排除（带原因），方案 id 全库唯一
    assert len(all_ids) == len(set(all_ids)) == len(real_library.schemes) + len(real_library.excluded)
    assert {scheme.id for scheme in real_library.schemes} | {entry.id for entry in real_library.excluded} == set(all_ids)
    # 被排除的方案：要么采集状态不可用，要么一行都导入不了
    for entry in real_library.excluded:
        assert entry.reasons and (entry.row_count == 0 or "没有可导入的检查项" in entry.reasons[0])

    loaded_rows = 0
    for scheme in real_library.schemes:
        text = (m.LIBRARY_DIR / "rules_md" / f"{scheme.province}.md").read_text(encoding="utf-8")
        table = next(table for table in parse_rules_markdown(text, scheme.province) if table.scheme_id == scheme.id)
        # 表里的第 N 行就是清单里的第 N 行：可导入的「要求」原样是表里的文字，未导入的也是
        placed = {(item.row, item.check.raw) for item in scheme.items} | {(row.row, row.value) for row in scheme.skipped}
        assert placed == {(index, row.value) for index, row in enumerate(table.items, start=1)}, scheme.id
        assert scheme.row_count == len(table.items)
        # 没有两条检查项落在同一个检测项上（发起接口会拒绝重复的检测项）
        keys = [item.key for item in scheme.items]
        assert len(keys) == len(set(keys)), scheme.id
        assert scheme.status in m.LOADABLE_STATUSES and scheme.items
        loaded_rows += len(table.items)
    # 库里全部检查项行 = 可选方案里的行 + 被排除方案里的行
    assert all_rows == loaded_rows + sum(entry.row_count for entry in real_library.excluded)


def test_real_library_marks_every_reason_with_a_known_label(real_library):
    # 2026-12-23 按用户提供的暗标编制规范重做后，库里没有未导入的行：对不上目录、取值规范化不了的要求不进表
    reasons = {row.reason for scheme in real_library.schemes for row in scheme.skipped}
    assert not reasons, [(scheme.id, row.row, row.reason) for scheme in real_library.schemes for row in scheme.skipped]
    for scheme in real_library.schemes:
        assert scheme.skipped_count == 0 and scheme.row_count == scheme.import_count, scheme.id
        text = (m.LIBRARY_DIR / "rules_md" / f"{scheme.province}.md").read_text(encoding="utf-8")
        table = next(table for table in parse_rules_markdown(text, scheme.province) if table.scheme_id == scheme.id)
        # 检查项表不写等级：表里没有「未明确」「一般项」这类等级；每一条都是废标项，没有备注与逐行的等级依据
        assert {row.level for row in table.items} <= {""}, scheme.id
        for item in scheme.items:
            assert (item.check.level, item.check.level_source, item.check.note) == ("fatal", "scheme", None), (scheme.id, item.row)
            assert not hasattr(item.check.source, "level_basis")


def test_no_two_rows_land_on_one_catalog_item(real_library):
    """同一个检测项上只落一行：重做后的库里没有「两条要求对到同一个检测项」的行（此前广西 6 条方案的「目录字号 三号 / 目录正文字号 四号」是这种例子）。"""
    for scheme in real_library.schemes:
        assert not [row for row in scheme.skipped if row.reason == m.CONFLICT], scheme.id
        keys = [item.key for item in scheme.items]
        assert len(keys) == len(set(keys)), scheme.id


def test_every_loaded_scheme_passes_the_start_endpoint_normalization(real_library):
    """一条官方方案全量提交能通过发起接口的校验与规范化（``create_scheme_task`` 用的同一个函数，不连库）。"""
    catalog = blind_check_api._catalog_from_schema(load_schema())
    # 吉林 12-1、湖北 10-1（原文没写后果的文件，照样是废标项）、内蒙古 16-1（54 行）
    for scheme_id in ("12-1", "10-1", "16-1"):
        assert real_library.get(scheme_id) is not None, scheme_id
    assert len(real_library.schemes) >= 3
    for scheme in real_library.schemes:
        body = SchemeStartRequest(
            document_id=uuid4(), name=scheme.name, source_kind="official", official_scheme_id=scheme.id,
            items=[item.to_input() for item in scheme.items],
        )
        # 任何一项出不了完整形态，这里会抛 422 的 HTTPException
        normalized = blind_check_api._normalize_items(body.items, catalog)
        assert len(normalized) == scheme.import_count, scheme.id
        assert len(scheme.id) <= blind_check_api._SCHEME_ID_MAX_LENGTH
        # 发起时重新规范化出来的机器值、等级、出处，与装载时的逐项一致
        assert [item.value for item in normalized] == [item.check.value for item in scheme.items], scheme.id
        assert [(item.level, item.level_source) for item in normalized] == [(item.check.level, item.check.level_source) for item in scheme.items]
        assert [item.source.model_dump() for item in normalized] == [item.check.source.model_dump() for item in scheme.items]
        assert blind_check_api._scheme_billing(normalized, catalog).mode in ("free", "paid")


# ---------------------------------------------------------------------------
# 核对脚本：一致的库通过；库自身的登记漂移与装载不一致分开报告
# ---------------------------------------------------------------------------


def test_verify_script_passes_on_a_consistent_library(tmp_path, capsys):
    from backend.scripts import blind_check_official_verify as verify

    root = write_library(tmp_path, province_甲(), province_乙())
    schema_path = tmp_path / "schema.json"
    schema_path.write_text(json.dumps(SCHEMA, ensure_ascii=False), encoding="utf-8")

    assert verify.main(["--library", str(root), "--schema", str(schema_path)]) == 0
    output = capsys.readouterr().out
    assert "方案：库里 5 条 = 装载 3 条 + 排除 2 条" in output
    assert "检查项表：22 行 = 可导入 12 + 未导入 10" in output
    assert "未导入原因：conflict 2、duplicate 1、empty 1、legacy_item 2、unmapped 2、value_gap 1" in output
    assert "等级：检查项不分等级，一律按废标项计（fatal/scheme 12）" in output
    assert "核对通过" in output


def test_verify_script_separates_library_registration_drift_from_loading_mismatches(tmp_path, capsys):
    from backend.scripts import blind_check_official_verify as verify

    root = write_library(tmp_path, province_甲(), province_乙())
    schema_path = tmp_path / "schema.json"
    schema_path.write_text(json.dumps(SCHEMA, ensure_ascii=False), encoding="utf-8")
    options = ["--library", str(root), "--schema", str(schema_path)]

    # 库自身的登记漂移：md 表里「不允许出现企业标识」的要求是「是」，JSON 登记成了「否」
    drifted = province_甲()
    drifted["schemes"][0]["unmapped_items"][0]["value"] = "否"
    write_province(root, drifted)
    assert verify.main(options) == 1
    output = capsys.readouterr().out
    assert "官方方案库自身的登记与 md 表不一致（1 处" in output and "登记的是「否」" in output
    assert "装载结果与源文件不一致" not in output
    assert verify.main([*options, "--allow-drift"]) == 0  # 只报告、不判失败
    capsys.readouterr()

    # 装载与源文件不一致：JSON 的 value_gaps 里有一条对不上任何未导入行
    broken = province_甲()
    broken["schemes"][0]["value_gaps"].append({"item": "标题 | 一级标题字号", "value": "不存在的取值", "problem": "示例"})
    write_province(root, broken)
    assert verify.main([*options, "--allow-drift"]) == 1
    assert "装载结果与源文件不一致（1 条）" in capsys.readouterr().out
    m.clear_cache()


def test_verify_script_reports_an_unreadable_library_with_exit_code_2(tmp_path, capsys):
    from backend.scripts import blind_check_official_verify as verify

    assert verify.main(["--library", str(tmp_path / "nowhere")]) == 2
    assert "官方方案库装载失败" in capsys.readouterr().out
