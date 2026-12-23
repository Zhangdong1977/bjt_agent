"""暗标旧流程（插件 ``plugin_legacy``）待确认降噪与「工具报错」修复（2026-12-23）。

背景（用户 13552542653 2026-12-22 的三个任务）：4608 段的文档检查 23 分钟，结论里除真正的
格式结论外还有 6 张待确认卡。逐项核对后发现没有一条是文档的问题：

* 「必要的文档检查工具未成功完成：word_check_objects」——那个工具只要 1 秒，是被证据预算
  规则**跳过**的，却写成了工具失败；同一任务还另有一张「检查在时间预算内未完全完成」。
* 「字体、字号…无法完全确认」——生产近 60 天 58 个有字体结果的任务 58 个都是 partial，原因
  全是同一条：插件读不出目录条目/域代码所在段落的字体属性。干净文档因此永远拿不到「通过」。
* 「左对齐、首行缩进…无法核对」「文件属性残留编辑环境标识需人工确认」「是否设置封面、目录
  无法自动确认」——插件读不到的维度每轮各写一套、文件属性没有固定口径、预算耗尽后没有证据。

纯单测：不连数据库 / Redis，不请求 conftest 的任何 fixture。
"""

from __future__ import annotations

import base64
import json
import logging
from types import SimpleNamespace

import pytest

from backend.agent import blind_check_agent as agent_module
from backend.agent.blind_check_agent import (
    EVIDENCE_BUDGET_RATIO,
    LIGHT_TOOLS,
    MEDIUM_TOOLS,
    _assess_metadata,
    _build_coverage_report,
    _build_deterministic_arguments,
    _dimension_interpretations,
    _incomplete_run_finding,
    _mark_tolerated_partial,
    _select_deterministic_tools,
    _settle_deterministic_dimensions,
    _summarize,
    _supplementary_evidence_plan,
    _unsupported_dimension_findings,
    _unsupported_dimensions,
)
from backend.agent.tools import vsto_chunked as chunked_module
from backend.agent.tools.vsto_chunked import MAX_CHUNK_CHARACTERS, ChunkedVstoTool

# 2026-12-22 生产原文（用户 13552542653 粘贴的暗标要求）。
UNSUPPORTED_PRODUCTION = ["文字加粗", "段落对齐方式（左对齐）", "首行缩进（2 字符）"]
USER_REQUIREMENT = (
    "技术标（暗标）文件制作要求：\n"
    "1、版面要求：A4 纸张大小。\n"
    "2、颜色要求：所有文字、图、表均为黑色。\n"
    "3、字体要求：标题及正文部分所用文字均采用“宋体 ”四号“常规 ”字；所有字体均不得出现加粗、加色、倾斜、下划线等标记。\n"
    "4、排版要求：页边距要求上边距 2.5 厘米，其余均为 2 厘米；不得设置封面、目录；正文行间距为固定值 30 磅；"
    "文字内容（含正文标题、正文）统一设为左对齐；首行缩进\n2 字符；段落前后不设置空行；不得设置页眉、页脚和页码；\n"
    "5、图、表要求：图内的字体、字号不作要求。表内文字均采用“宋体 ”四号“常规 ”字，均不得出现加粗、加色、倾斜、下划线等标记；"
    "表内文字设为上下居中、左对齐，\n特殊格式（首行缩进）为无。图、表整体对齐形式统一设为居中对齐，不得将表格以图片格式插入技术标（暗标）文件。\n"
    "6、页数要求：不超过 600 页。\n"
    "7、其他：构成投标文件的“技术暗标 ”的正文中均不得出现供应商的名称和其他可识别供应商身份的任何标记。"
)
UNREADABLE_FONT_REASON = "部分文字的字体属性混合、未定义或无法读取"


# ---------------------------------------------------------------------------
# 要求解析：页边距「上边距 X，其余均 Y」
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_top_margin_with_rest_of_sides_parses_to_per_side():
    """此前这句被解析成「四边均为 2 厘米」，每份文档多一条页边距假违规，模型还得重查一遍。"""
    arguments, notes = _build_deterministic_arguments(USER_REQUIREMENT)
    assert notes == []
    assert arguments["word_check_page_setup"] == {
        "margin_top_cm": 2.5,
        "margin_bottom_cm": 2.0,
        "margin_left_cm": 2.0,
        "margin_right_cm": 2.0,
    }


@pytest.mark.unit
def test_margin_pair_and_rest_phrases():
    only = lambda text: _build_deterministic_arguments(text)[0]["word_check_page_setup"]  # noqa: E731
    assert only("页边距：上下边距 2.5 厘米，左右边距 2 厘米") == {
        "margin_top_cm": 2.5, "margin_bottom_cm": 2.5, "margin_left_cm": 2.0, "margin_right_cm": 2.0,
    }
    assert only("页边距：左右均 2 厘米，其余 2.5cm") == {
        "margin_top_cm": 2.5, "margin_bottom_cm": 2.5, "margin_left_cm": 2.0, "margin_right_cm": 2.0,
    }
    # 「距上边界」是页眉页脚到页边的距离，不是页边距
    assert only("页眉距上边界 1.5 厘米，页脚距下边界 1.75 厘米；页边距均为 2.5 厘米") == {"margin_cm": 2.5}
    # 「以上 2 厘米」不是上边距
    assert only("页边距留白 2 厘米以上 2 厘米，上下左右统一 2 厘米") == {"margin_cm": 2.0}
    # 只认出部分边、又写了「其余 X 厘米」却认不全：不比数值，也不落统一边距
    arguments, notes = _build_deterministic_arguments("页边距上边距 2.5 厘米，装订线距左边 0.5 厘米，其余 2 厘米")
    assert arguments["word_check_page_setup"] == {"margin_top_cm": 2.5, "margin_bottom_cm": 2.0, "margin_left_cm": 2.0, "margin_right_cm": 2.0}


@pytest.mark.unit
def test_margin_phrases_that_should_stay_unparsed():
    arguments, notes = _build_deterministic_arguments("页边距按招标文件要求执行，其余边距 2 厘米")
    assert arguments["word_check_page_setup"] == {"check_margins": False}
    assert any("页边距" in note for note in notes)


# ---------------------------------------------------------------------------
# 要求解析：「段落前后不设置空行」
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_no_empty_line_phrases_enable_space_check_with_zero_points():
    for text in (
        "段落前后不设置空行",
        "段前段后不留空行",
        "正文段落之间不得出现任何空行",
        "段落前后无空行，行距固定值 30 磅",
        "禁止空行",
    ):
        paragraph = _build_deterministic_arguments(text)[0]["word_check_paragraph_format"]
        assert paragraph["check_space"] is True, text
        assert paragraph["space_before_pt"] == 0.0 and paragraph["space_after_pt"] == 0.0, text
    # 没提行距时不查行距
    assert _build_deterministic_arguments("段落前后不设置空行")[0]["word_check_paragraph_format"]["check_line_spacing"] is False


@pytest.mark.unit
def test_no_empty_line_phrase_selects_paragraph_tool_and_is_explained_to_the_model():
    assert "word_check_paragraph_format" in _select_deterministic_tools("宋体四号，段落前后不设置空行")
    interpretations = _dimension_interpretations("宋体四号，段落前后不设置空行")
    assert len(interpretations) == 1
    assert "段前、段后间距均为 0 磅" in interpretations[0]
    # 写了段前/段后数值的要求按数值核对，不再解释「空行」的说法
    assert _dimension_interpretations("段前 0 磅，段后 0 磅") == []
    assert _dimension_interpretations("正文宋体四号") == []


@pytest.mark.unit
def test_empty_line_phrase_for_tables_only_is_not_a_body_requirement():
    arguments, _ = _build_deterministic_arguments("表内不得有空行；正文宋体四号")
    assert arguments["word_check_paragraph_format"] == {"check_line_spacing": False, "check_space": False}
    # 「空白页」「行距」都不是空行
    assert _build_deterministic_arguments("不得插入空白页，行距固定值 28 磅")[0]["word_check_paragraph_format"]["check_space"] is False


@pytest.mark.unit
def test_explicit_spacing_numbers_win_over_empty_line_phrase():
    paragraph = _build_deterministic_arguments("段前段后间距为 3 磅，段落前后不设置空行")[0]["word_check_paragraph_format"]
    assert paragraph["space_before_pt"] == 3.0 and paragraph["space_after_pt"] == 3.0


# ---------------------------------------------------------------------------
# 插件读不到的维度
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_unsupported_dimensions_from_the_production_requirement():
    assert _unsupported_dimensions(USER_REQUIREMENT) == UNSUPPORTED_PRODUCTION


@pytest.mark.unit
def test_unsupported_dimensions_ignore_table_clauses_and_side_indents():
    text = "正文左对齐，左侧缩进 0 字符，右侧缩进：0字符。表内文字居中、首行缩进为无，不得加粗。"
    assert _unsupported_dimensions(text) == ["段落对齐方式（左对齐）"]
    assert _unsupported_dimensions("正文宋体四号，固定行距 28 磅") == []


@pytest.mark.unit
def test_unsupported_dimensions_fall_back_to_one_card_for_whatever_the_model_missed():
    labels = UNSUPPORTED_PRODUCTION
    # 模型一个都没提 → 一张卡列全
    cards = _unsupported_dimension_findings(labels, [{"verdict": "compliant", "title": "页边距符合", "description": "…"}])
    assert len(cards) == 1 and cards[0]["verdict"] == "unknown"
    assert "段落对齐方式（左对齐）" in cards[0]["description"]
    assert "首行缩进（2 字符）" in cards[0]["description"]
    assert "文字加粗" in cards[0]["description"]
    # 模型已经合并写过对齐 + 缩进 → 只补加粗
    covered = [{"verdict": "unknown", "title": "左对齐与首行缩进需人工核对", "description": "插件读不到对齐方式与缩进"}]
    cards = _unsupported_dimension_findings(labels, covered)
    assert len(cards) == 1 and "文字加粗" in cards[0]["description"] and "对齐" not in cards[0]["description"]
    assert _unsupported_dimension_findings([], []) == []


# ---------------------------------------------------------------------------
# 执行顺序与预算跳过
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_light_tools_run_first_and_are_never_starved_by_the_budget():
    selected = _select_deterministic_tools("A4，宋体四号，固定值28磅，标题最多3级，不得插入图片，不得电子签章，无页眉页脚")
    tiers = [0 if name in LIGHT_TOOLS else (1 if name in MEDIUM_TOOLS else 2) for name in selected]
    assert tiers == sorted(tiers)
    assert selected[0] == "word_check_page_setup" and "word_check_objects" in LIGHT_TOOLS
    assert "word_check_objects" not in MEDIUM_TOOLS


@pytest.mark.asyncio
@pytest.mark.unit
async def test_budget_skip_is_flagged_so_it_can_be_told_apart_from_a_failure():
    agent = object.__new__(agent_module.BlindCheckAgent)
    agent.total_budget_seconds = 100
    agent._clock = lambda: 100 * EVIDENCE_BUDGET_RATIO + 1
    agent._started_at = 0.0
    agent._tool_observations = []
    agent.budget_notes = []
    agent.tools = {"word_check_text_style": SimpleNamespace(execute=None)}

    observation = await agent._collect_tool("word_check_text_style", expected_font="宋体")

    assert observation["success"] is False
    assert observation["skipped_for_budget"] is True
    assert "预算" in observation["error"]


@pytest.mark.asyncio
@pytest.mark.unit
async def test_object_inventory_is_not_skipped_even_after_the_budget_is_spent():
    executed: list[str] = []

    async def _execute(**_kwargs):
        executed.append("objects")
        return SimpleNamespace(success=True, content="{}", error=None)

    agent = object.__new__(agent_module.BlindCheckAgent)
    agent.total_budget_seconds = 100
    agent._clock = lambda: 100.0  # 早已超过 60% 的证据预算
    agent._started_at = 0.0
    agent._tool_observations = []
    agent.budget_notes = []
    agent.tools = {"word_check_objects": SimpleNamespace(execute=_execute)}

    observation = await agent._collect_tool("word_check_objects", allow_images=True)

    assert observation["success"] is True and executed == ["objects"]
    assert agent.budget_notes == []


def _incomplete_card(*, degraded=None, skipped=(), failed=()):
    return _incomplete_run_finding(degraded, list(skipped), list(failed))


@pytest.mark.unit
def test_incomplete_run_is_one_card_that_separates_skipped_from_failed():
    skipped = [{"tool": "word_check_objects", "skipped_for_budget": True}]
    failed = [{"tool": "word_check_headers_footers", "error": "VSTO 工具调用超时"}]
    card = _incomplete_card(degraded="智能研判超过时间预算", skipped=skipped, failed=failed)
    assert card["title"] == "检查未完整完成" and card["verdict"] == "unknown"
    assert "智能研判超过时间预算" in card["description"]
    # 被跳过的维度说「因时间不足未能检查」，用中文维度名
    assert "因时间不足未能检查：图片与图形对象" in card["description"]
    # 真失败的工具才叫「未能完成」，带原因
    assert "以下检查项未能完成：页眉页脚与页码（VSTO 工具调用超时）" in card["description"]
    assert "word_check" not in card["description"] and "word_check" not in card["title"]


@pytest.mark.unit
def test_incomplete_run_card_is_absent_when_nothing_is_missing():
    assert _incomplete_card() is None
    only_skipped = _incomplete_card(skipped=[{"tool": "word_check_objects", "skipped_for_budget": True}])
    assert only_skipped["title"] == "检查未完整完成" and "因时间不足未能检查：图片与图形对象" in only_skipped["description"]
    only_failed = _incomplete_card(failed=[{"tool": "word_check_signatures", "error": "boom"}])
    assert only_failed["title"] == "部分检查项未能执行，建议重新检查"


# ---------------------------------------------------------------------------
# 字体检查：只差特殊字符读不出时按已检查部分下结论
# ---------------------------------------------------------------------------


def _text_style_observation(**overrides):
    data = {
        "coverage": "partial",
        "checked_count": 371_319,
        "violation_count": 0,
        "violations": [],
        "unknown_reasons": [UNREADABLE_FONT_REASON],
        "truncated": False,
        "scope": {"kind": "whole_document", "paragraph_start": 1, "paragraph_end": 4608, "uncovered_ranges": []},
        "expected": {
            "font": "宋体", "font_far_east": "宋体", "size_pt": 14, "color_rgb": [0, 0, 0],
            "no_italic": True, "no_underline": True, "white_background": False,
        },
    }
    data.update(overrides)
    return {"tool": "word_check_text_style", "success": True, "content": "", "error": None, "data": data}


@pytest.mark.unit
def test_clean_text_style_scan_is_tolerated():
    observation = _text_style_observation()
    assert _mark_tolerated_partial([observation]) == ["word_check_text_style"]
    assert observation["data"]["tolerated_partial"] is True


@pytest.mark.unit
@pytest.mark.parametrize(
    "overrides",
    [
        {"violations": [{"rule_id": "text.size", "evidence_text": "x"}], "violation_count": 1},
        {"unknown_reasons": [UNREADABLE_FONT_REASON, "文字字符数超过工具上限，仅覆盖前 250000 个字符"]},
        {"unknown_reasons": ["第 801–1800 段未能读取（Word 工具调用未成功），该范围未检查"]},
        {"unknown_reasons": []},
        {"truncated": True},
        {"scope": {"kind": "whole_document", "uncovered_ranges": [[801, 1800]]}},
        {"coverage": "complete"},
    ],
)
def test_text_style_partial_is_tolerated_only_for_the_unreadable_character_reason(overrides):
    observation = _text_style_observation(**overrides)
    assert _mark_tolerated_partial([observation]) == []
    assert "tolerated_partial" not in observation["data"]


@pytest.mark.unit
def test_other_tools_are_never_tolerated():
    observation = _text_style_observation()
    observation["tool"] = "word_check_paragraph_format"
    assert _mark_tolerated_partial([observation]) == []


@pytest.mark.unit
def test_tolerated_dimension_no_longer_blocks_an_overall_pass():
    marked = _text_style_observation()
    _mark_tolerated_partial([marked])
    coverage = _build_coverage_report([marked])
    item = coverage["word_check_text_style"]
    assert item["coverage"] == "partial" and item["tolerated"] is True and item["status"] == "pass"
    summary = _summarize([{"verdict": "compliant", "severity": "info", "title": "字体"}], coverage=coverage)
    assert summary["overall"] == "pass"
    assert summary["coverage_complete"] is True
    assert summary["coverage_incomplete_tools"] == []
    assert summary["coverage_tolerated"] == ["word_check_text_style"]
    assert summary["coverage_incomplete_details"] == []
    # 未经 _mark_tolerated_partial 打标的 partial 行为不变：仍然挡住 pass
    plain = _build_coverage_report([_text_style_observation()])
    assert "tolerated" not in plain["word_check_text_style"]
    assert _summarize([], coverage=plain)["overall"] == "unknown"


@pytest.mark.unit
def test_model_text_style_unknown_card_is_replaced_by_an_honest_compliant_card():
    observation = _text_style_observation()
    _mark_tolerated_partial([observation])
    unknown = {
        "verdict": "unknown", "category": "format", "severity": "info",
        "title": "字体、字号、加粗倾斜下划线与文字颜色无法完全确认", "description": "部分文字的字体属性混合…",
        "rule_references": ["text.font", "text.size", "text.color"],
    }
    other = {"verdict": "compliant", "title": "页边距符合", "rule_references": ["page.margins"]}
    mixed = {"verdict": "unknown", "title": "字体与行距都读不出", "rule_references": ["text.font", "paragraph.line_spacing"]}

    settled = _settle_deterministic_dimensions(
        [unknown, other, mixed], [observation], _assess_metadata({}), USER_REQUIREMENT, UNSUPPORTED_PRODUCTION
    )

    assert settled[1] is other and settled[2] is mixed
    card = settled[0]
    assert card["verdict"] == "compliant" and card["title"] == "文字字体、字号、颜色、修饰未发现违规"
    assert "全文已检查 371,319 个字符" in card["description"]
    assert "字体（宋体）" in card["description"] and "字号（14 磅）" in card["description"]
    assert "未计入判定" in card["description"]
    # 要求里的「不得加粗」插件查不了，如实说明
    assert "不得加粗" in card["description"]
    assert card["rule_references"] == ["text.font", "text.size", "text.color"]


@pytest.mark.unit
def test_text_style_unknown_card_that_cites_a_paragraph_is_left_to_the_model():
    """模型引用了可定位的段落（采样里看到疑似别的字体）：这不是「读不出属性」，不能换成符合卡。"""
    observation = _text_style_observation()
    _mark_tolerated_partial([observation])
    suspicious = {
        "verdict": "unknown", "title": "标题疑似使用了黑体", "rule_references": ["text.font"],
        "evidences": [{"text": "技术标响应情况", "paragraph_index": 3, "story": "main", "locateable": True}],
    }
    unreadable = {
        "verdict": "unknown", "title": "字体无法完全确认", "rule_references": ["text.font"],
        "evidences": [{"text": "部分文字的字体属性混合、未定义或无法读取", "locateable": False}],
    }

    settled = _settle_deterministic_dimensions(
        [suspicious, unreadable], [observation], _assess_metadata({}), "正文宋体四号", []
    )

    assert settled[0] is suspicious and settled[0]["verdict"] == "unknown"
    # 换上的卡按工具实际检查过的维度写（字体、字号、倾斜、下划线；要求没提颜色所以不提颜色）
    assert settled[1]["verdict"] == "compliant" and settled[1]["title"] == "文字字体、字号、修饰未发现违规"


@pytest.mark.unit
def test_compliant_card_does_not_claim_a_colour_check_when_the_requirement_never_mentioned_colour():
    observation = _text_style_observation()
    _mark_tolerated_partial([observation])
    [card] = _settle_deterministic_dimensions(
        [{"verdict": "unknown", "title": "字体", "rule_references": ["text.font"]}],
        [observation], _assess_metadata({}), "正文宋体四号，不得倾斜、下划线", [],
    )
    assert "颜色" not in card["description"] and "颜色" not in card["title"]
    assert "倾斜、下划线" in card["description"]
    # 没有 tolerated 的字体结果时，模型的卡原样保留
    plain = _text_style_observation()
    untouched = _settle_deterministic_dimensions(
        [{"verdict": "unknown", "title": "字体", "rule_references": ["text.font"]}],
        [plain], _assess_metadata({}), "正文宋体四号", [],
    )
    assert untouched[0]["verdict"] == "unknown"


# ---------------------------------------------------------------------------
# 文件属性
# ---------------------------------------------------------------------------

_WPS_RECORD = base64.b64encode(json.dumps({"hdid": "31053976004c390e5df668900b14e495", "userId": "562752724"}).encode()).decode()
_WPS_ENVIRONMENT = {
    "template": "Normal.dotm",
    "custom:ICV": "E546CFFB42FE4FDF8D47C62FF395BA67_12",
    "custom:KSOProductBuildVer": "2052-12.1.0.29690",
    "custom:KSOTemplateDocerSaveRecord": _WPS_RECORD,
}


@pytest.mark.unit
def test_metadata_assessment_separates_identity_from_environment_records():
    assessment = _assess_metadata(_WPS_ENVIRONMENT)
    assert assessment["identity_fields"] == {} and assessment["identity_risk"] is False
    assert assessment["other_custom_properties"] == {}
    assert set(assessment["environment_records"]) == {"ICV", "KSOProductBuildVer", "KSOTemplateDocerSaveRecord"}
    assert assessment["environment_records"]["KSOTemplateDocerSaveRecord"]["record_fields"] == ["hdid", "userId"]
    # 只报字段名，不展开值
    assert "562752724" not in json.dumps(assessment, ensure_ascii=False)


@pytest.mark.unit
def test_metadata_assessment_flags_real_identity_and_suspicious_content():
    assessment = _assess_metadata({**_WPS_ENVIRONMENT, "author": "33280", "last_author": "景景", "title": "河北某某科技有限公司投标文件"})
    assert assessment["identity_fields"] == {"author": "33280", "last_author": "景景"}
    assert "title" in assessment["suspicious_content_fields"]
    assert assessment["identity_risk"] is True
    # 软件通用署名不算身份
    assert _assess_metadata({"author": "WPS Office", "last_author": "Administrator"})["identity_risk"] is False
    # 看不懂的自定义属性不能当成「干净」
    unknown_custom = _assess_metadata({"custom:编制单位": "某某公司"})
    assert unknown_custom["other_custom_properties"] == {"编制单位": "某某公司"}


@pytest.mark.unit
def test_metadata_unknown_card_is_settled_only_when_there_is_nothing_to_identify():
    assessment = _assess_metadata(_WPS_ENVIRONMENT)
    unknown = {
        "verdict": "unknown", "category": "metadata", "title": "文件属性中残留编辑环境标识，需人工确认是否清理",
        "description": "自定义属性含 WPS 账号用户标识…", "rule_references": ["metadata.properties", "metadata.comments_revisions"],
    }
    [card] = _settle_deterministic_dimensions([unknown], [], assessment, USER_REQUIREMENT, [])
    assert card["verdict"] == "compliant" and card["title"] == "文件属性未发现供应商身份信息"
    assert "编辑环境记录" in card["description"] and "账号数字 ID" in card["description"] and "设备标识哈希" in card["description"]
    assert "建议提交前" in card["description"]

    # 有作者 → 不动模型的卡
    with_author = _assess_metadata({**_WPS_ENVIRONMENT, "author": "33280"})
    settled = _settle_deterministic_dimensions([dict(unknown)], [], with_author, USER_REQUIREMENT, [])
    assert settled[0]["verdict"] == "unknown"
    # 有看不懂的自定义属性 → 也不动
    unknown_custom = _assess_metadata({"custom:编制单位": "某某公司"})
    settled = _settle_deterministic_dimensions([dict(unknown)], [], unknown_custom, USER_REQUIREMENT, [])
    assert settled[0]["verdict"] == "unknown"


# ---------------------------------------------------------------------------
# 端到端（真 BlindCheckAgent，broker / LLM 打桩）
# ---------------------------------------------------------------------------


class _Broker:
    """不出网、不连库：按脚本返回工具结果；指定工具推进假时钟，模拟慢扫描。"""

    def __init__(self, *, overview=None, results=None, fail_on=None, error="VSTO 工具调用超时", slow=None, now=None):
        self.overview = overview or {}
        self.results = results or {}
        self.fail_on = fail_on
        self.error = error
        self.slow = slow or {}
        self.now = now if now is not None else [0.0]
        self.calls: list[str] = []

    async def request(self, tool_name, arguments, **_options):
        self.calls.append(tool_name)
        if tool_name in self.slow:
            self.now[0] += self.slow[tool_name]
        if tool_name == self.fail_on:
            return {"success": False, "data": {}, "content": "", "error": self.error}
        if tool_name == "word_get_overview":
            data = {"snapshot_id": "snap-1", "paragraph_count": 100, "document_revision": "a|b|100|100|hash", **self.overview}
        elif tool_name in self.results:
            data = self.results[tool_name]
        else:
            data = {"coverage": "complete", "checked_count": 10, "violation_count": 0, "violations": []}
        return {"success": True, "data": data, "content": json.dumps(data, ensure_ascii=False), "error": None}


class _LLM:
    def __init__(self, findings):
        self.findings = findings
        self.calls = 0
        self.context: dict | None = None

    async def generate(self, messages=None, tools=None):
        self.calls += 1
        for message in reversed(list(messages)):
            content = str(getattr(message, "content", "") or "")
            if '"mandatory_evidence"' in content:
                start = content.find("{")
                try:
                    self.context = json.loads(content[start:])
                except ValueError:
                    self.context = None
                break
        return SimpleNamespace(
            content=json.dumps({"summary": {"overall": "pass"}, "findings": self.findings}, ensure_ascii=False),
            thinking=None, tool_calls=None, finish_reason="stop",
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=10, total_tokens=20),
        )


def _build_agent(monkeypatch, tmp_path, broker, llm, requirement):
    import backend.services.usage_recorder as usage_recorder
    from backend.config import get_settings

    monkeypatch.setattr(agent_module, "VstoToolBroker", lambda **_kwargs: broker)
    monkeypatch.setattr(agent_module, "create_llm_client", lambda **_kwargs: llm)
    monkeypatch.setattr(usage_recorder, "instrument_llm_client", lambda client: client)
    monkeypatch.setattr(get_settings(), "workspace_dir", tmp_path)
    return agent_module.BlindCheckAgent(
        task_id="task-1",
        tool_session_id="session-1",
        requirement_text=requirement,
        session_factory=None,
        clock=lambda: broker.now[0],
    )


_COMPLIANT_FONT = {"verdict": "compliant", "category": "format", "title": "字体字号符合要求", "description": "全文宋体四号"}


@pytest.mark.asyncio
@pytest.mark.unit
async def test_slow_scan_no_longer_turns_into_a_fake_tool_error(monkeypatch, tmp_path):
    """复现 2026-12-22：全文扫描把证据预算吃光，后面的维度被跳过。"""
    broker = _Broker(slow={"word_check_text_style": 1_000})
    llm = _LLM([_COMPLIANT_FONT])
    agent = _build_agent(
        monkeypatch, tmp_path, broker, llm, "正文宋体四号，行距固定值 28 磅，标题最多 3 级，不得插入图片"
    )

    result = await agent.run_blind_check()

    # 秒级的对象盘点排在全文扫描之前，照常执行；被跳过的是两个全文扫描
    assert broker.calls.index("word_check_objects") < broker.calls.index("word_check_text_style")
    assert "word_check_paragraph_format" not in broker.calls and "word_check_heading_numbering" not in broker.calls
    assert result["summary"]["overall"] == "unknown"
    system_cards = [f for f in result["findings"] if f["category"] == "other"]
    assert len(system_cards) == 1
    card = system_cards[0]
    assert card["title"] == "检查未完整完成"
    assert "因时间不足未能检查：段落格式（行距/间距）、标题样式与编号" in card["description"]
    assert "未能完成：" not in card["description"]  # 没有工具真的失败
    assert not any("word_" in json.dumps(f, ensure_ascii=False) for f in result["findings"])
    assert result["summary"]["blocked_by"] == [
        {"tool": "word_check_paragraph_format", "label": "段落格式（行距/间距）"},
        {"tool": "word_check_heading_numbering", "label": "标题样式与编号"},
    ]


@pytest.mark.asyncio
@pytest.mark.unit
async def test_really_failed_tool_is_still_reported_with_its_reason(monkeypatch, tmp_path):
    broker = _Broker(fail_on="word_check_headers_footers", error="VSTO 工具调用超时，文档可能已关闭或页面未连接")
    llm = _LLM([_COMPLIANT_FONT])
    agent = _build_agent(monkeypatch, tmp_path, broker, llm, "正文宋体四号，无页眉页脚")

    result = await agent.run_blind_check()

    system_cards = [f for f in result["findings"] if f["category"] == "other"]
    assert len(system_cards) == 1
    assert system_cards[0]["title"] == "部分检查项未能执行，建议重新检查"
    assert "页眉页脚与页码（VSTO 工具调用超时" in system_cards[0]["description"]
    assert "因时间不足" not in system_cards[0]["description"]


@pytest.mark.asyncio
@pytest.mark.unit
async def test_degraded_summary_also_gets_the_single_incomplete_card(monkeypatch, tmp_path):
    broker = _Broker(slow={"word_check_text_style": 1_400})
    llm = _LLM([_COMPLIANT_FONT])
    agent = _build_agent(monkeypatch, tmp_path, broker, llm, "正文宋体四号，标题最多 3 级")

    result = await agent.run_blind_check()

    system_cards = [f for f in result["findings"] if f["category"] == "other"]
    assert len(system_cards) == 1
    assert system_cards[0]["title"] == "检查未完整完成"
    assert "证据采集耗时较长" in system_cards[0]["description"]
    assert "因时间不足未能检查：标题样式与编号" in system_cards[0]["description"]


@pytest.mark.asyncio
@pytest.mark.unit
async def test_clean_document_can_pass_despite_unreadable_toc_characters(monkeypatch, tmp_path):
    broker = _Broker(results={"word_check_text_style": _text_style_observation()["data"]})
    llm = _LLM([{
        "verdict": "unknown", "category": "format", "severity": "info",
        "title": "字体、字号、加粗倾斜下划线与文字颜色无法完全确认",
        "description": "仍有一部分文字的字体属性为混合、未定义或无法读取",
        "rule_references": ["text.font", "text.size", "text.color"],
    }])
    agent = _build_agent(monkeypatch, tmp_path, broker, llm, "正文宋体四号，黑色")

    result = await agent.run_blind_check()

    summary = result["summary"]
    assert summary["overall"] == "pass"
    assert summary["coverage_complete"] is True and summary["coverage_tolerated"] == ["word_check_text_style"]
    assert summary["coverage_incomplete_details"] == []
    assert [f["verdict"] for f in result["findings"]] == ["compliant"]
    assert result["findings"][0]["title"] == "文字字体、字号、颜色、修饰未发现违规"
    # 模型拿到的上下文里带着 tolerated 标记，正常情况下它会自己写 compliant
    text_style = next(
        item for item in llm.context["mandatory_evidence"] if item.get("tool") == "word_check_text_style"
    )
    assert text_style["data"]["tolerated_partial"] is True


@pytest.mark.asyncio
@pytest.mark.unit
async def test_real_font_violations_are_never_tolerated(monkeypatch, tmp_path):
    violating = _text_style_observation(
        violations=[{"rule_id": "text.size", "evidence_text": "标题", "page_number": 1, "paragraph_index": 2}],
        violation_count=1,
    )["data"]
    broker = _Broker(results={"word_check_text_style": violating})
    llm = _LLM([{
        "verdict": "violation", "severity": "critical", "title": "标题字号不是四号",
        "description": "1 处 16 磅", "rule_references": ["text.size"],
    }])
    agent = _build_agent(monkeypatch, tmp_path, broker, llm, "正文宋体四号")

    result = await agent.run_blind_check()

    assert result["summary"]["overall"] == "fail"
    assert result["findings"][0]["verdict"] == "violation"
    assert "coverage_tolerated" not in result["summary"]


@pytest.mark.asyncio
@pytest.mark.unit
async def test_wps_environment_records_alone_do_not_leave_a_metadata_unknown(monkeypatch, tmp_path):
    broker = _Broker(overview={"metadata": _WPS_ENVIRONMENT})
    llm = _LLM([{
        "verdict": "unknown", "category": "metadata", "severity": "info",
        "title": "文件属性中残留编辑环境标识，需人工确认是否清理",
        "description": "自定义属性含 WPS 账号用户标识", "rule_references": ["metadata.properties"],
    }])
    agent = _build_agent(monkeypatch, tmp_path, broker, llm, "正文宋体四号，不得出现供应商名称")

    result = await agent.run_blind_check()

    [card] = result["findings"]
    assert card["verdict"] == "compliant" and "编辑环境记录" in card["description"]
    assert result["summary"]["overall"] == "pass"
    # 预判结果确实进了模型上下文
    assert llm.context["metadata_assessment"]["identity_risk"] is False
    assert "KSOTemplateDocerSaveRecord" in llm.context["metadata_assessment"]["environment_records"]


@pytest.mark.asyncio
@pytest.mark.unit
async def test_author_in_document_properties_stays_a_violation(monkeypatch, tmp_path):
    broker = _Broker(overview={"metadata": {**_WPS_ENVIRONMENT, "author": "33280", "last_author": "景景"}})
    llm = _LLM([{
        "verdict": "violation", "severity": "critical", "category": "metadata",
        "title": "文档属性中残留编制人员身份信息", "description": "作者：33280",
        "rule_references": ["metadata.properties"],
    }])
    agent = _build_agent(monkeypatch, tmp_path, broker, llm, "正文宋体四号，不得出现供应商名称")

    result = await agent.run_blind_check()

    assert result["findings"][0]["verdict"] == "violation"
    assert result["summary"]["overall"] == "fail"


@pytest.mark.asyncio
@pytest.mark.unit
async def test_cover_and_toc_get_cheap_evidence_before_the_full_scans(monkeypatch, tmp_path):
    broker = _Broker(fail_on="word_search", error="VSTO 工具调用超时")
    llm = _LLM([{
        "verdict": "compliant", "category": "format", "title": "未设置封面与目录",
        "rule_references": ["document.cover", "document.toc"],
    }])
    agent = _build_agent(monkeypatch, tmp_path, broker, llm, "正文宋体四号，不得设置封面、目录，左对齐")

    result = await agent.run_blind_check()

    calls = broker.calls
    assert "word_check_format" in calls and "word_search" in calls
    assert calls.index("word_check_format") < calls.index("word_check_text_style")
    # 采样/检索进了模型上下文
    tools_in_context = [item.get("tool") for item in llm.context["mandatory_evidence"]]
    assert "word_check_format" in tools_in_context and "word_search" in tools_in_context
    # 「目录」检索失败只是少一条线索：不算必要的检查没做成，也不进覆盖度
    assert not [f for f in result["findings"] if f["category"] == "other"]
    assert "word_search" not in result["summary"]["coverage"]
    # 没有封面/目录/对齐/缩进字样的要求不发这两个调用
    assert _supplementary_evidence_plan("正文宋体四号", "snap-1") == []


@pytest.mark.asyncio
@pytest.mark.unit
async def test_dimensions_the_plugin_cannot_read_end_up_in_one_card(monkeypatch, tmp_path):
    broker = _Broker()
    llm = _LLM([{
        "verdict": "unknown", "category": "format", "title": "左对齐与首行缩进 2 字符需人工核对",
        "description": "插件读不到段落对齐方式与首行缩进", "rule_references": [],
    }])
    agent = _build_agent(monkeypatch, tmp_path, broker, llm, "正文宋体四号，左对齐，首行缩进 2 字符，不得加粗")

    result = await agent.run_blind_check()

    unknowns = [f for f in result["findings"] if f["verdict"] == "unknown"]
    # 模型写了「对齐 + 缩进」一张，代码只补「加粗」
    assert [f["title"] for f in unknowns] == ["左对齐与首行缩进 2 字符需人工核对", "以下格式要求未能自动检查，需人工核对"]
    assert unknowns[1]["description"].count("文字加粗") == 1 and "对齐" not in unknowns[1]["description"]
    assert llm.context["unsupported_requirements"] == ["段落对齐方式（左对齐）", "首行缩进（2 字符）", "文字加粗"]
    # 没有这类要求时上下文里没有这个键
    llm_without = _LLM([_COMPLIANT_FONT])
    agent_without = _build_agent(monkeypatch, tmp_path, _Broker(), llm_without, "正文宋体四号")
    await agent_without.run_blind_check()
    assert "unsupported_requirements" not in llm_without.context
    assert "dimension_interpretations" not in llm_without.context


@pytest.mark.asyncio
@pytest.mark.unit
async def test_production_requirement_is_checked_in_a_single_pass(monkeypatch, tmp_path):
    """用户 2026-12-22 的原文：确定性阶段一次扫完行距与间距，页边距按四边核对。"""
    broker = _Broker()
    llm = _LLM([_COMPLIANT_FONT])
    agent = _build_agent(monkeypatch, tmp_path, broker, llm, USER_REQUIREMENT)

    result = await agent.run_blind_check()

    paragraph_calls = [c for c in broker.calls if c == "word_check_paragraph_format"]
    assert paragraph_calls == ["word_check_paragraph_format"]  # 行距 + 间距一次扫完
    assert llm.context["dimension_interpretations"]
    page_setup = result["summary"]["coverage"]["word_check_page_setup"]
    assert page_setup["status"] == "pass" and page_setup["violation_count"] == 0
    assert "因时间不足" not in json.dumps(result["findings"], ensure_ascii=False)


# ---------------------------------------------------------------------------
# 分块工具：研判阶段复用已完成的全文扫描
# ---------------------------------------------------------------------------


class _Remote:
    """代替 VstoRemoteTool：记录调用，每次返回字体/段落两类违规的完整结果。"""

    def __init__(self, name="word_check_text_style"):
        self.name = name
        self.description = "fake"
        self.default_timeout_seconds = None
        self.calls: list[dict] = []
        self.broker = SimpleNamespace(fetch_late_result=self._no_late)

    @property
    def parameters(self):
        return {"type": "object", "properties": {}, "additionalProperties": False}

    async def _no_late(self, _call_id):
        return None

    async def request_raw(self, arguments, *, timeout_seconds=None, use_cache=True):
        args = dict(arguments)
        self.calls.append(args)
        data = {
            "tool": self.name,
            "scope": {"kind": "whole_document", "paragraph_start": 1, "paragraph_end": 100, "scope_complete": True},
            "coverage": "partial",
            "checked_count": 100,
            "violation_count": 7,
            "violations": [
                {"rule_id": "text.size", "paragraph_index": 1},
                {"rule_id": "text.font", "paragraph_index": 2},
                {"rule_id": "text.color", "paragraph_index": 3},
                {"rule_id": "text.italic", "paragraph_index": 4},
                {"rule_id": "text.underline", "paragraph_index": 5},
                {"rule_id": "text.background", "paragraph_index": 6},
                {"rule_id": "text.highlight", "paragraph_index": 7},
            ]
            if self.name == "word_check_text_style"
            else [
                {"rule_id": "paragraph.line_spacing", "paragraph_index": 1},
                {"rule_id": "paragraph.space_after", "paragraph_index": 2},
            ],
            "unknown_reasons": [UNREADABLE_FONT_REASON] if self.name == "word_check_text_style" else [],
            "truncated": False,
            "expected": {"font": "宋体"},
        }
        return {"success": True, "data": data, "content": json.dumps(data), "error": None, "snapshot_id": "snapshot-1"}


def _tool(name="word_check_text_style"):
    tool = ChunkedVstoTool(inner=_Remote(name))
    tool.configure(total_paragraphs=100)  # ≤ SINGLE_SHOT_MAX_PARAGRAPHS：每次调用就是一次全文结果
    return tool


@pytest.mark.asyncio
@pytest.mark.unit
async def test_subset_dimensions_reuse_the_earlier_scan_without_calling_the_plugin(caplog):
    tool = _tool()
    first = await tool.request_raw(
        {"expected_font": "宋体", "expected_size_pt": 14, "expected_color_rgb": [0, 0, 0], "check_white_background": True, "snapshot_id": "s"}
    )
    assert first["success"] is True and "reused" not in first and first["data"]["violation_count"] == 7

    # 不再要求倾斜/下划线/白底：维度是上一次的子集。字体、字号、颜色省略时插件按内置默认值
    # （宋体 / 14 磅 / 黑色）照查，所以它们仍然是本次的维度，只是期望值与上一次相同。
    with caplog.at_level(logging.INFO, logger="backend.agent.tools.vsto_chunked"):
        second = await tool.request_raw({"require_no_italic": False, "require_no_underline": False})

    assert len(tool._inner.calls) == 1
    assert second["reused"] is True
    assert [v["rule_id"] for v in second["data"]["violations"]] == ["text.size", "text.font", "text.color", "text.highlight"]
    assert second["data"]["violation_count"] == 4
    assert second["data"]["unknown_reasons"] == [UNREADABLE_FONT_REASON]
    assert second["data"]["expected"] == {
        "font": "宋体", "font_far_east": "宋体", "size_pt": 14.0, "color_rgb": [0.0, 0.0, 0.0],
        "no_italic": False, "no_underline": False, "white_background": False,
    }
    assert "reused an earlier whole-document scan" in caplog.text
    # 上一次的结果没被改写
    assert first["data"]["violation_count"] == 7 and first["data"]["expected"] == {"font": "宋体"}


@pytest.mark.asyncio
@pytest.mark.unit
async def test_different_expectation_or_new_dimension_triggers_a_real_rescan():
    tool = _tool()
    await tool.request_raw({"expected_font": "宋体", "expected_size_pt": 14})
    await tool.request_raw({"expected_font": "宋体", "expected_size_pt": 12})
    assert len(tool._inner.calls) == 2  # 期望字号不同
    await tool.request_raw({"expected_font": "宋体", "expected_size_pt": 14, "check_white_background": True})
    assert len(tool._inner.calls) == 3  # 多了上次没查的维度（白底）
    await tool.request_raw({"expected_font": "宋体", "expected_size_pt": 14})
    assert len(tool._inner.calls) == 3  # 相同参数走记忆化


@pytest.mark.asyncio
@pytest.mark.unit
async def test_paragraph_format_spacing_subset_reuses_the_line_spacing_scan():
    tool = _tool("word_check_paragraph_format")
    await tool.request_raw({"line_spacing_rule": "exactly", "line_spacing_pt": 30, "space_before_pt": 0, "space_after_pt": 0})
    second = await tool.request_raw({"check_line_spacing": False, "check_space": True, "space_before_pt": 0, "space_after_pt": 0})

    assert len(tool._inner.calls) == 1 and second["reused"] is True
    assert [v["rule_id"] for v in second["data"]["violations"]] == ["paragraph.space_after"]
    assert second["data"]["expected"] == {
        "check_line_spacing": False, "check_space": True, "space_before_pt": 0.0, "space_after_pt": 0.0,
        "line_spacing_rule": None, "line_spacing_pt": None, "line_spacing_multiple": None,
    }
    # 只查过间距、现在要查行距：上一次的结果里没有行距维度，必须真扫
    spacing_only = _tool("word_check_paragraph_format")
    await spacing_only.request_raw({"check_line_spacing": False, "check_space": True, "space_before_pt": 0, "space_after_pt": 0})
    third = await spacing_only.request_raw({"check_line_spacing": True, "line_spacing_rule": "exactly", "line_spacing_pt": 30, "check_space": False})
    assert len(spacing_only._inner.calls) == 2 and "reused" not in third


@pytest.mark.asyncio
@pytest.mark.unit
async def test_truncated_results_and_failures_are_never_reused():
    tool = _tool()
    remote = tool._inner
    original = remote.request_raw

    async def truncated(arguments, **options):
        result = await original(arguments, **options)
        result["data"]["truncated"] = True
        return result

    remote.request_raw = truncated
    await tool.request_raw({"expected_font": "宋体"})
    second = await tool.request_raw({"expected_size_pt": 14})
    assert len(remote.calls) == 2 and "reused" not in second


@pytest.mark.asyncio
@pytest.mark.unit
async def test_text_style_chunks_default_to_the_schema_character_ceiling():
    tool = _tool()
    await tool.request_raw({"expected_font": "宋体"})
    assert tool._inner.calls[0]["max_characters"] == MAX_CHUNK_CHARACTERS == 1_000_000
    # 调用方显式给了上限时尊重调用方（字符上限不是检查维度，不影响结果复用）
    explicit = _tool()
    await explicit.request_raw({"expected_font": "宋体", "max_characters": 50_000})
    assert explicit._inner.calls[0]["max_characters"] == 50_000
    paragraph = _tool("word_check_paragraph_format")
    await paragraph.request_raw({"line_spacing_pt": 30})
    assert "max_characters" not in paragraph._inner.calls[0]


@pytest.mark.unit
def test_dimension_signature_follows_plugin_defaults():
    omitted = chunked_module._dimension_signature("word_check_text_style", {})
    explicit = chunked_module._dimension_signature(
        "word_check_text_style",
        {"expected_font": "宋体", "expected_size_pt": 14, "expected_color_rgb": [0, 0, 0], "require_no_italic": True, "require_no_underline": True},
    )
    assert omitted == explicit
    assert chunked_module._dimension_signature("word_check_heading_numbering", {}) is None
