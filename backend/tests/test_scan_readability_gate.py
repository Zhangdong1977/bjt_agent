# -*- coding: utf-8 -*-
"""扫描投标件可读性门禁（2026-12-29 生产反馈）——纯逻辑测试，不连库。

生产事实：615 页扫描标书（MRC 压缩）解析后 OCR 全盲（1,230 张图层中位识别 0 字），A002 据此报了 10 条
「章节缺失」，全部 inherited critical + 涉废标。本文件覆盖：
- 可读性判定：扫描件 + 图数够多 + OCR 中位字数极低才算低可读；正常扫描件、图太少、非扫描件、行形状不对都不算；
- 缺席类断言的识别：生产 11 条 A002 行的标题、「全篇未见」「未加盖」「签字栏空白」命中；
  「混入招标文件评分标准原文」「不一致」「未见异常」、只说招标文件侧缺席的不命中；
- 门禁动作：critical 降 major、不涉废标、标待确认并写明原因；major / minor 只标待确认；提示性行不动；
- 接在汇总层 stage1 末尾：生产形态的上下文跑 run_stage1，报告说明与 stats 可见；不低可读时不动。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from backend.agent.report_agent import rejection_level_from_items
from backend.services.review_consolidation import scan_gate as sg
from backend.services.review_consolidation.pipeline import (
    ConsolidationContext,
    ConsolidationOptions,
    run_stage1,
)

# 生产任务 50848ee3 的 A002 清单行标题（全部 inherited critical、涉废标）
PROD_A002_TITLES = [
    ("第7~16页混入招标文件评分标准原文", False),          # 肯定性断言，不是缺席
    ("投标文件缺附件一响应书章节", True),
    ("投标文件缺附件二报价一览表", True),
    ("投标文件缺附件三、四偏离表", True),
    ("响应服务计划缺模板表头文字", True),
    ("投标文件缺附件六项目业绩一览表", True),
    ("投标文件缺附件七、八人员两张表", True),
    ("投标文件缺附件十、十一证明书", True),
    ("投标文件缺投标文件目录", True),
    ("投标文件缺三张评审项目响应资料表", True),
]


# ------------------------------------------------------------------ 可读性判定


def _rows(document_id, texts, status="ok"):
    return [(document_id, f"page_{i + 1}_img_1.jpg", status, None, t) for i, t in enumerate(texts)]


def test_mrc_layers_are_low_yield():
    """生产形态：615 页 × 2 层，背景层 0～36 字、前景层 0 字 → 中位 0 字、低可读。"""
    texts = []
    for i in range(615):
        texts.append("广东包于科有限分" if i % 20 == 0 else "")
        texts.append("")
    facts = sg.scan_facts_from_annotations(
        _rows("d1", texts), {"d1": {"is_scanned": True, "pages_total": 615, "no_text_layer_pages": 615}},
    )
    assert facts.low_yield is True and facts.scanned is True
    assert (facts.images, facts.median_ocr_chars, facts.pages) == (1230, 0, 615)


def test_normal_scan_is_not_low_yield():
    texts = ["目录 评审项目响应资料表 4 一、响应书 11 " * 12 for _ in range(615)]     # ~500 字/页
    facts = sg.scan_facts_from_annotations(_rows("d1", texts), {"d1": {"is_scanned": True, "pages_total": 615}})
    assert facts.low_yield is False and facts.scanned is True and facts.median_ocr_chars >= 200


def test_low_yield_needs_scanned_flag_and_enough_images():
    # 图太少（一张营业执照）：不判
    assert sg.scan_facts_from_annotations(_rows("d1", [""] * 5), {"d1": {"is_scanned": True}}).low_yield is False
    # OCR 几乎为空但 coverage 没说是扫描件（图很少、只有一两页的附件）：不判
    assert sg.scan_facts_from_annotations(_rows("d1", [""] * 40), {"d1": {"is_scanned": False}}).low_yield is False
    # coverage_summary 是 JSON 字符串 / 缺失也能读
    assert sg.scan_facts_from_annotations(_rows("d1", [""] * 40), {"d1": '{"is_scanned": true}'}).low_yield is True
    assert sg.scan_facts_from_annotations(_rows("d1", [""] * 40), {"d1": "not json"}).low_yield is False
    assert sg.scan_facts_from_annotations(_rows("d1", [""] * 40), {}).low_yield is False
    # 行形状不对：跳过
    assert sg.scan_facts_from_annotations([("d1", "a.jpg"), None], {"d1": {"is_scanned": True}}).images == 0
    assert sg.scan_facts_from_annotations([], None).low_yield is False


def test_one_low_yield_volume_is_enough_when_bid_has_several_pdfs():
    rows = _rows("d1", ["正文" * 300] * 100) + _rows("d2", [""] * 60)
    coverage = {"d1": {"is_scanned": True, "pages_total": 100}, "d2": {"is_scanned": True, "pages_total": 60}}
    facts = sg.scan_facts_from_annotations(rows, coverage)
    # 数字只报读不出来的那一卷（d2：60 张、0 字、60 页）
    assert facts.low_yield is True and facts.images == 60 and facts.pages == 60
    assert facts.to_dict() == {
        "scanned": True, "images": 60, "median_ocr_chars": 0, "pages": 60, "low_yield": True,
    }


# ------------------------------------------------------------------ 缺席类断言识别


def test_production_a002_titles():
    for title, expected in PROD_A002_TITLES:
        assert sg.is_absence_claim(title) is expected, title
    assert sg.is_absence_claim("全篇 55 页：未见\"响应书／投标书\"标题及附件一固定文字") is True
    assert sg.is_absence_claim("投标函未加盖投标人公章") is True
    assert sg.is_absence_claim("授权委托书签字栏空白") is True
    assert sg.is_absence_claim("报价一览表金额未填写") is True


def test_non_absence_statements_are_not_gated():
    assert sg.is_absence_claim("公章中的投标人名称与投标文件中填写的不一致") is False
    assert sg.is_absence_claim("投标文件结构完整，未见异常") is False
    assert sg.is_absence_claim("逐项核对后未发现不符合项") is False
    assert sg.is_absence_claim("章节齐全、无缺失") is False
    assert sg.is_absence_claim("招标文件未提供投标文件格式模板") is False, "只说招标文件侧缺席的不管"
    assert sg.is_absence_claim("投标文件未见招标文件模板要求的响应书章节") is True
    assert sg.is_absence_claim("") is False
    assert sg.is_absence_claim("产品存在缺陷") is False          # 缺陷不是缺席
    assert sg.is_absence_claim("性能缺少说明") is True


# ------------------------------------------------------------------ 门禁动作


def _row(key, title, severity="critical", **extra):
    row = {
        "key": key, "rule_code": key.split("-")[0], "title": title, "problem": title + "。",
        "severity": severity, "severity_source": "inherited", "severity_inherited": True,
        "rejection_related": True, "needs_confirmation": False, "confirm_reason": None,
        "location": {"doc": "投标文件（扫描12.29.pdf）", "pages": [], "location_text": ""},
    }
    row.update(extra)
    return row


LOW = sg.BidScanFacts(scanned=True, images=1230, median_ocr_chars=0, pages=615, low_yield=True)
OK = sg.BidScanFacts(scanned=True, images=615, median_ocr_chars=620, pages=615, low_yield=False)


def test_gate_demotes_critical_absence_rows_on_low_yield_scan():
    rows = [_row(f"A002-01-{i:02d}", title) for i, (title, _e) in enumerate(PROD_A002_TITLES, start=1)]
    rows += [
        _row("E001-01-01", "投标函未加盖投标人公章"),
        _row("B001-01-03", "未提供营业执照", severity="major"),
        _row("A008-01-01", "报价超出最高限价"),                                   # 不是缺席：不动
        dict(_row("A013-01-01", "未见章节标题层级"), hint="precheck"),              # 提示性行：不动
        _row("A002-01-09", "投标文件缺投标文件目录", confirm_reason="扫描件识别率低，需人工翻阅第1~4页原件复核"),
    ]

    handled = sg.apply_scan_readability_gate(rows, LOW)

    gated = {row["key"]: row for row in handled}
    # 「混入评分标准原文」那条不是缺席断言，不处理
    assert "A002-01-01" not in gated and rows[0]["severity"] == "critical" and rows[0]["rejection_related"] is True
    assert "A008-01-01" not in gated and "A013-01-01" not in gated
    assert len(handled) == len(PROD_A002_TITLES) - 1 + 2 + 1
    for key, row in gated.items():
        assert row["severity"] == "major" and row["rejection_related"] is False, key
        assert row["needs_confirmation"] is True and row["confirm_reason"], key
        assert row["scan_readability_gate"] is True
    assert "扫描件且 OCR 识别率很低" in gated["A002-01-02"]["confirm_reason"]
    # critical → major 的行留了原等级、来源改写；本来就是 major 的只标待确认
    assert gated["A002-01-02"]["severity_before_scan_gate"] == "critical"
    assert gated["A002-01-02"]["severity_source"] == "scan_readability" and gated["A002-01-02"]["severity_inherited"] is False
    assert "severity_before_scan_gate" not in gated["B001-01-03"] and gated["B001-01-03"]["severity_source"] == "inherited"
    # 已有待确认原因的保留
    assert gated["A002-01-09"]["confirm_reason"].startswith("扫描件识别率低")
    # 只有缺席类断言的清单：门禁前是「高」（涉废标 + 严重 + 已坐实），门禁后不再计涉废标 → 「低」
    only_absence = [_row("A002-01-08", "投标文件缺投标文件目录"), _row("E001-01-01", "投标函未加盖投标人公章")]
    assert rejection_level_from_items(only_absence)[0] == "高"
    sg.apply_scan_readability_gate(only_absence, LOW)
    assert rejection_level_from_items(only_absence)[0] == "低"

    note = sg.scan_gate_note(LOW, handled)
    assert "1,230" not in note and "1230 张页图中位识别 0 字/张" in note
    assert f"{len(handled)} 条「未见 / 缺失」类结论无法核实，已改为待确认" in note
    assert "不再定为严重、不计涉废标" in note and "请人工翻阅原件核对" in note


def test_gate_is_noop_when_scan_is_readable_or_facts_missing():
    rows = [_row("A002-01-08", "投标文件缺投标文件目录"), _row("E001-01-01", "投标函未加盖投标人公章")]
    snapshot = [dict(r) for r in rows]
    assert sg.apply_scan_readability_gate(rows, OK) == []
    assert sg.apply_scan_readability_gate(rows, None) == []
    assert rows == snapshot


# ------------------------------------------------------------------ 汇总层接线


def _a002_context(tmp_path, facts):
    tender = tmp_path / "tender_parsed.md"
    tender.write_text("# 第三部分 供应商须知\n\n供应商应将投标文件装订成册，并填写\"投标文件目录\"。\n", encoding="utf-8")
    todos = [SimpleNamespace(id="t1", rule_doc_name="A002 检查投标文件结构与招标文件提供的模板一致性.md",
                             rule_doc_path="docs/rules/A002 检查投标文件结构与招标文件提供的模板一致性.md", result=None)]
    explanations = [
        ("投标文件结构与招标文件提供的模板一致性检查", "critical", "投标文件未见招标文件模板\"附件一：响 应 书\"整个章节。"),
        ("投标文件结构与招标文件提供的模板一致性检查", "critical", "投标文件第 7~16 页出现招标文件评分标准原文，属招标文件评审内容被整段搬入投标文件。"),
        ("投标文件结构与招标文件提供的模板一致性检查", "critical", "投标文件未见招标文件\"投标文件的组成\"明确要求的\"投标文件目录\"。"),
    ]
    findings = [
        SimpleNamespace(rule_doc_name=todos[0].rule_doc_name, check_item_name=item, severity=severity,
                        is_compliant=False, explanation=text, suggestion="补齐。", bid_content="",
                        tender_requirement="", location="")
        for item, severity, text in explanations
    ]
    return ConsolidationContext(
        task_id="task-scan",
        todos=todos, findings=findings,
        options=ConsolidationOptions(consolidation_enabled=False, grouping_enabled=False, score_table_enabled=False),
        tender_docs=[("d1", "招标文件", str(tender))],
        bid_scan_facts=facts,
    )


def test_stage1_gates_absence_rows_on_low_yield_scan(tmp_path):
    ctx = _a002_context(tmp_path, LOW)
    asyncio.run(run_stage1(ctx))
    assert ctx.stats["scan_gated"] == 2 and ctx.stats["scan_gated_critical"] == 2
    assert any("扫描件且 OCR 识别率低" in note for note in ctx.degraded)
    assert all(row["severity"] == "major" for row in ctx.rows if row.get("scan_readability_gate"))


def test_stage1_does_nothing_when_scan_is_readable(tmp_path):
    ctx = _a002_context(tmp_path, OK)
    asyncio.run(run_stage1(ctx))
    assert "scan_gated" not in ctx.stats
    assert not any(row.get("scan_readability_gate") for row in ctx.rows)
