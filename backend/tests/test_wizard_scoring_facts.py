# -*- coding: utf-8 -*-
"""评分项「得分依据是否为投标人既有事实」判据（33 号 §5.1 / §5.2）——纯逻辑测试，不连库/Redis。

生产证据（32 号 §5.1/§5.3）：
- d90043a0：被门禁拦住的 7 项（获奖/研发团队规模/绩效评价…）全是企业资质/历史类，技术标正文写不出来，
  用户 19 分 37 秒点 39 次确认全部 422 后流失。
- 覆盖矩阵 87 个「已覆盖」里 12 项实为「需投标人自有事实才能得分」（持证人数、车辆行驶证、过往经验），
  正文处理是对的（留「（请补充）」），但矩阵给了虚假安心。

评分项原文：7 项取自复盘 C-findings §5.1 与 C-wizards.csv；12 项按复盘描述复原。
"""
from __future__ import annotations

import pytest

from backend.agent import bid_wizard_agent as wiz

# ------------------------------------------------------------------ d90043a0 的 7 项阻断（原文）

_D900_BLOCKED = [
    ("优质工程情况", "近3年获得优质工程奖项，每项得2分，最高6分"),
    ("影响招投标工作公正性行为的凭证", "提供无影响招投标公正性行为的证明材料，负分项"),
    ("企业创新成果", "近3年企业创新成果（专利/软著）每项得1分"),
    ("创新激励机制", "有创新激励机制并有效实施的得2分"),
    ("研发团队规模", "研发团队人员数量不少于30人的得3分"),
    ("科研经费占比", "近3年科研经费占营业收入比例不低于3%的得2分"),
    ("绩效评价", "承包商履约评价A级得40分，B级得30分，C级得10分"),
]


def _d900_analysis() -> dict:
    return {
        "scoring_items": [
            {"title": title, "weight": "2分", "criteria": criteria} for title, criteria in _D900_BLOCKED
        ]
    }


def test_d900_ledger_blocked_items_is_empty():
    """验收：用 d90043a0 的评分台账跑 gate_blocking_scoring_items，阻断项为 0（大纲无任何对应章节）。"""
    spec = [{"node_id": "1", "title": "施工组织设计", "level": 1, "summary": ""}]
    assert wiz.gate_blocking_scoring_items(spec, _d900_analysis()) == []


def test_d900_items_recognized_as_bidder_facts():
    for title, criteria in _D900_BLOCKED:
        assert wiz.is_bidder_fact_scoring_item(title, criteria), title
        # 不被误判成商务项（它们是技术分，只是靠附件得——与 is_business 是两回事）
        assert not wiz.is_business_scoring_item(title, criteria), title


def test_gate_also_exempt_via_extended_vocabulary():
    """第二道防线：扩词表独立生效（即使第一道判据漏了，证书/获奖/凭证类也不阻断）。"""
    analysis = {"scoring_items": [{"title": "荣誉奖项", "weight": "1分", "criteria": "获得省级荣誉"}]}
    spec = [{"node_id": "1", "title": "别的章", "level": 1, "summary": ""}]
    assert wiz.gate_blocking_scoring_items(spec, analysis) == []


# ------------------------------------------------------------------ 必须继续阻断的技术项（防豁免过宽）

_MUST_BLOCK = [
    ("技术规范书应答", "★条款逐条应答，完全满足得12分"),
    ("总体建设方案", "内容完整、针对性强得9分"),
    ("大修技术方案", "工艺合理、参数明确得8分"),
    ("维保期承诺", "承诺延长维保期得2分"),
    ("响应文件制作", "目录索引编排清楚得满分"),
    ("供应商后评估", "有上一年度后评估评分的按比例计算"),  # 既有测试固定为阻断项（11-25 生产行为）
    ("环境影响评价", "按规范开展环境影响评价并给出结论"),
    ("安全评价方案", "安全评价方法与结论合理得3分"),
    ("研发项目管理方案", "研发流程、配置管理与质量保证措施完善得5分"),
    ("技术创新方案", "技术创新点及可行性论证充分得4分"),
    ("履约保障措施", "履约保障措施具体可行得3分"),
    ("技术方案", ""),
]


def test_real_technical_items_still_block():
    analysis = {"scoring_items": [{"title": t, "weight": "3分", "criteria": c} for t, c in _MUST_BLOCK]}
    spec = [{"node_id": "1", "title": "完全无关的章", "level": 1, "summary": ""}]
    blocking = [item["title"] for item in wiz.gate_blocking_scoring_items(spec, analysis)]
    assert blocking == [t for t, _ in _MUST_BLOCK]


def test_ambiguous_words_exempt_only_in_bidder_fact_form():
    """歧义词（评价/研发/创新/履约）：既有事实复合词豁免，技术内容复合词不豁免。"""
    exempt = ["绩效评价", "履约评价", "研发团队规模", "创新成果", "企业创新激励机制", "信用评价记录"]
    block = ["环境影响评价", "安全评价", "研发项目管理方案", "技术创新方案", "履约保障措施", "履约承诺"]
    for title in exempt:
        assert wiz._is_certificate_like_scoring_item(title, ""), title
    for title in block:
        assert not wiz._is_certificate_like_scoring_item(title, ""), title


def test_technical_item_blocked_when_covered_is_not_listed():
    analysis = {"scoring_items": [{"title": "技术规范书应答", "weight": "12分", "criteria": "★条款逐条应答"}]}
    spec = [{"node_id": "2", "title": "技术规范书应答", "level": 1, "summary": ""}]
    assert wiz.gate_blocking_scoring_items(spec, analysis) == []


# ------------------------------------------------------------------ 12 个过度认领评分项（§5.2）

# 复盘 C-findings §5.3：6c7c21e6/2eb1ffd3 ×3、6d2019f4 ×3、77bec711 ×1 —— 另按描述补齐同类形态到 12 项
_OVERCLAIMED = [
    ("服务团队作业人员", "每有1人持证得1分，最高6分"),
    ("专用车辆", "需提供车辆行驶证，每辆得0.5分，最高2分"),
    ("仪表工具", "需提供实物照片和发票，每套得1分，最高4分"),
    ("无线网络规划经验", "承担过无线网络规划项目的，每个得1分，最高5分"),
    ("工具", "提供软件license证明的得3分"),
    ("资质", "具有相应资质的得2.5分"),
    ("绿色认证", "具有绿色认证证书的得10分"),
    ("类似项目业绩", "近3年承担过类似项目，每个得2分"),
    ("项目管理人员", "每提供1名注册建造师加1分"),
    ("检测设备", "须提供设备产权证明，每台得1分"),
    ("体系认证", "具有ISO体系认证证书的得3分"),
    ("履约评价", "提供上年度业主履约评价证明的得2分"),
]


def test_all_twelve_overclaimed_items_recognized_as_bidder_facts():
    for title, criteria in _OVERCLAIMED:
        assert wiz.is_bidder_fact_scoring_item(title, criteria), (title, criteria)


def _claiming_spec() -> list[dict]:
    """每个评分项都有同名章节「点了名」——改前矩阵会据此算成「已覆盖」。"""
    return [
        {"node_id": str(index + 1), "title": title, "level": 1, "summary": f"响应得分点：{title}（请补充）"}
        for index, (title, _) in enumerate(_OVERCLAIMED)
    ]


def test_overclaimed_items_no_longer_counted_as_covered():
    """验收：12 个过度认领评分项全部不再标「已覆盖」。"""
    analysis = {"scoring_items": [{"title": t, "weight": "2分", "criteria": c} for t, c in _OVERCLAIMED]}
    items = wiz.scoring_items_of(analysis)
    assert len(items) == 12
    matrix = wiz.score_coverage_matrix(_claiming_spec(), [str(i) for i in range(1, 13)], items)
    assert [row["title"] for row in matrix if row["covered_by"]] == []
    assert all(row["needs_bidder_facts"] is True for row in matrix)
    # 它们靠附件得分、不是商务分——但「资质」这类本来就落在商务词表里（既有 E3 行为），不强行改判
    business_titles = {row["title"] for row in matrix if row["is_business"]}
    assert business_titles <= set(t for t, _ in _OVERCLAIMED)
    assert len(business_titles) < len(matrix)


def test_matrix_computes_needs_facts_when_item_lacks_the_field():
    """存量调用方直接传裸 items（无 needs_bidder_facts 字段）：矩阵自行现算，行为一致。"""
    items = [{"title": t, "weight": "2分", "criteria": c} for t, c in _OVERCLAIMED]
    matrix = wiz.score_coverage_matrix(_claiming_spec(), [str(i) for i in range(1, 13)], items)
    assert [row["title"] for row in matrix if row["covered_by"]] == []
    assert all(row["needs_bidder_facts"] for row in matrix)


def test_normal_technical_items_still_covered_by_named_chapter():
    """真正的技术项：同名章节仍算已覆盖（既有行为不回退）。"""
    spec = [
        {"node_id": "1", "title": "总体建设方案", "level": 1, "summary": "响应得分点：总体建设方案"},
        {"node_id": "2", "title": "技术规范书应答", "level": 1, "summary": ""},
    ]
    items = [
        {"title": "总体建设方案", "weight": "9分", "criteria": "内容完整"},
        {"title": "技术规范书应答", "weight": "12分", "criteria": "★条款逐条应答"},
    ]
    matrix = wiz.score_coverage_matrix(spec, ["1", "2"], items)
    by_title = {row["title"]: row for row in matrix}
    assert by_title["总体建设方案"]["covered_by"] == ["1"]
    assert by_title["技术规范书应答"]["covered_by"] == ["2"]
    assert by_title["总体建设方案"]["needs_bidder_facts"] is False
    assert by_title["技术规范书应答"]["needs_bidder_facts"] is False


def test_business_items_unchanged_in_matrix():
    items = [{"title": "报价", "weight": "60分", "criteria": "最低价得分", "is_business": True}]
    spec = [{"node_id": "2", "title": "商务标生成模块设计", "summary": "响应得分点：报价（60分）"}]
    row = wiz.score_coverage_matrix(spec, ["2"], items)[0]
    assert row["is_business"] is True and row["covered_by"] == []


# ------------------------------------------------------------------ 边界


def test_empty_and_blank_inputs():
    assert wiz.is_bidder_fact_scoring_item("", "") is False
    assert wiz.is_bidder_fact_scoring_item("   ", None) is False
    assert wiz.is_bidder_fact_scoring_item("技术方案", "") is False


def test_title_alone_needs_evidence_clause():
    """标题点名既有事实对象、但评审标准没要求出示证明 → 拿不准，按技术项（不豁免、可认领）。"""
    assert wiz.is_bidder_fact_scoring_item("项目经验", "针对本项目特点说明经验借鉴") is False
    assert wiz.is_bidder_fact_scoring_item("业绩", "内容完整") is False
    # 配上「提供证明材料」才是既有事实
    assert wiz.is_bidder_fact_scoring_item("业绩", "提供合同证明材料的得2分") is True


def test_generation_retry_not_triggered_by_bidder_fact_items():
    """generate_spec 的覆盖重试用同一个门禁清单：既有事实项不应触发「补章」重试。"""
    analysis = _d900_analysis()
    spec = [{"node_id": "1", "title": "施工组织设计", "level": 1, "summary": ""}]
    assert wiz.gate_blocking_scoring_items(spec, analysis) == []
    # 对照：技术项未覆盖时仍会触发
    analysis["scoring_items"].append({"title": "技术规范书应答", "weight": "12分", "criteria": "★条款逐条应答"})
    assert [i["title"] for i in wiz.gate_blocking_scoring_items(spec, analysis)] == ["技术规范书应答"]
