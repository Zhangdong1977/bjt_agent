"""汇总层（doc 29）单测：P0 清单 / 页码解析 / 原子化校验与兜底链 / 归组 / 评分表.

纯函数部分不依赖数据库与 LLM；编排（generate_overall_report）用脚本化假客户端，
通过注入 session_factory 验证预算、开关与降级。
"""

from __future__ import annotations

import asyncio
import copy
import io
import json
import os
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

from backend.services.review_consolidation import build_check_item_rows


def _todo(name, check_items=None, status="completed", result=None, tid=None):
    return {
        "id": tid or f"todo-{name[:4]}",
        "rule_doc_name": name,
        "status": status,
        "check_items": check_items,
        "result": result,
    }


def _items(*names):
    return [{"index": i + 1, "name": n, "suggested_keywords": []} for i, n in enumerate(names)]


def _finding(rule, check_item, severity, explanation, *, suggestion=None, page=None,
             requirement="招标要求原文", fid=None, bid="投标内容", **kw):
    row = {
        "id": fid,
        "rule_doc_name": rule,
        "check_item_name": check_item,
        "requirement_key": "req_001",
        "requirement_content": requirement,
        "bid_content": bid,
        "is_compliant": False,
        "severity": severity,
        "explanation": explanation,
        "suggestion": suggestion,
        "location_page": page,
    }
    row.update(kw)
    return row


# ---------------------------------------------------------------------------
# P0：build_check_item_rows
# ---------------------------------------------------------------------------

A009 = "A009 明确否决条款检查.md"
A004 = "A004 投标函检查.md"
A001 = "A001 招标文件基本信息检查.md"
B001 = "B001 资格要求检查.md"


def test_check_item_rows_one_row_per_finding_with_three_part_keys():
    todos = [_todo(A009, _items("集中列出否决条款的响应检查", "分散否决条款检查"))]
    findings = [
        _finding(A009, "集中列出否决条款的响应检查", "critical",
                 "4 份承诺书未加盖公章。", fid="f1"),
        _finding(A009, "分散否决条款检查", "major", "响应函落款签署栏空白。", fid="f2"),
        # 同一检查项下第二条明细：行序顺延，键不重复
        _finding(A009, "集中列出否决条款的响应检查", "major", "承诺函III未响应第5条。", fid="f3"),
    ]
    checklist = build_check_item_rows(findings, todos)

    assert checklist["mode"] == "check_item"
    assert checklist["degraded"] == []
    keys = [r["key"] for r in checklist["items"]]
    assert sorted(keys) == ["A009-01-01", "A009-01-02", "A009-02-01"]
    assert len(set(keys)) == 3 == len(findings)  # 每个不合规明细恰好一行
    assert checklist["stats"]["total"] == 3
    assert checklist["stats"] == {
        "total": 3, "critical": 1, "major": 2, "minor": 0,
        "rejection_related": 3, "needs_confirmation": 0, "grouped_duplicates": 0,
        "hints": 0,
    }
    assert checklist["rule_modes"] == {"A009": "check_item"}


def test_check_item_rows_field_shape():
    todos = [_todo(A004, _items("投标函盖章"))]
    findings = [_finding(
        A004, "投标函盖章", "major", "**投标函**未加盖法人章。金额大小写不一致。",
        suggestion="补盖法人章", page=3, requirement="投" * 260, fid="f9",
    )]
    row = build_check_item_rows(findings, todos)["items"][0]

    assert row["title"] == "投标函未加盖法人章"           # 第一句、去 md 标记
    assert row["problem"] == "**投标函**未加盖法人章。金额大小写不一致。"
    assert row["fix"] == "补盖法人章" and row["fix_derived"] is False
    assert len(row["basis"]) == 201                       # 招标书要求前 200 字
    assert row["location"] == {"doc": "", "pages": [3], "location_text": "第 3 页"}
    assert row["source_finding_id"] == "f9"
    assert row["rule_code"] == "A004" and row["rule_name"] == "A004 投标函检查"
    assert row["check_item"] == "投标函盖章" and row["check_no"] == 1
    assert row["rejection_related"] is False
    assert row["severity"] == "major" and row["severity_inherited"] is False
    assert row["score_refs"] == [] and row["group_id"] is None
    assert row["group_primary"] is True and row["group_size"] == 1
    assert "_unit" not in row                             # 内部字段不出报告


def test_check_no_falls_back_for_names_not_in_check_items():
    todos = [_todo(A009, _items("集中列出否决条款的响应检查"))]
    findings = [
        _finding(A009, "集中列出否决条款的响应检查", "critical", "一。"),
        # 子 agent 改写了标题（补字）：短的一方≥6 字且互为子串 → 认作同一个检查项，
        # 与上一条并入同一个包（行序顺延，键不冲突）
        _finding(A009, "集中列出否决条款的响应检查（完整）", "major", "二。"),
        # 完全对不上的两个检查项：行键用 90 起的序号，互不冲突
        _finding(A009, "报告格式检查", "major", "三。"),
        _finding(A009, "其他事项", "minor", "四。"),
    ]
    items = build_check_item_rows(findings, todos)["items"]
    assert {r["problem"]: r["check_no"] for r in items} == {
        "一。": 1, "二。": 1, "三。": 90, "四。": 91,
    }
    assert len({r["key"] for r in items}) == 4
    keys = sorted(r["key"] for r in items)
    assert keys == ["A009-01-01", "A009-01-02", "A009-90-01", "A009-91-01"]
    # 并入的包沿用首次出现的检查项名
    by_problem = {r["problem"]: r for r in items}
    assert by_problem["二。"]["check_item"] == "集中列出否决条款的响应检查"


def test_check_item_rows_sort_order_and_stats():
    todos = [
        _todo(A009, _items("否决条款响应")),
        _todo(A004, _items("投标函盖章", "报价一致性", "签署")),
        _todo(B001, _items("资格证明")),
        _todo(A001, _items("基本信息", "目录")),
    ]
    findings = [
        _finding(A001, "基本信息", "minor", "项目名称不一致。", page=3),
        _finding(A004, "投标函盖章", "critical", "投标函未加盖法人章。"),
        _finding(A004, "签署", "critical", "签字是否本人无法确认。"),
        _finding(B001, "资格证明", "major", "缺少财务报表。"),
        _finding(A004, "报价一致性", "critical", "大小写不一致。"),
        _finding(A009, "否决条款响应", "critical", "承诺函仅响应3/5项。"),
        _finding(A001, "目录", "minor", "目录页码与正文不符。"),
    ]
    checklist = build_check_item_rows(findings, todos)

    assert [r["key"] for r in checklist["items"]] == [
        "A009-01-01",   # 严重 + 规则直接涉废标
        "A004-01-01",   # 严重 → 规则编码 → 检查项序号
        "A004-02-01",
        "A004-03-01",   # 同等级内待确认靠后
        "B001-01-01",   # 重要
        "A001-01-01",   # 一般：有页码的在前
        "A001-02-01",
    ]
    assert [r["seq"] for r in checklist["items"]] == [1, 2, 3, 4, 5, 6, 7]
    assert checklist["stats"] == {
        "total": 7, "critical": 4, "major": 1, "minor": 2,
        "rejection_related": 2, "needs_confirmation": 1, "grouped_duplicates": 0,
        "hints": 0,
    }


@pytest.mark.parametrize("phrase", ["无法确认是否盖章", "签字待确认", "未能确认", "无法核实", "未能核实", "待核实"])
def test_needs_confirmation_keywords(phrase):
    todos = [_todo(A004, _items("签署"))]
    row = build_check_item_rows(
        [_finding(A004, "签署", "major", f"{phrase}。")], todos,
    )["items"][0]
    assert row["needs_confirmation"] is True


def test_needs_confirmation_negative():
    todos = [_todo(A004, _items("签署"))]
    row = build_check_item_rows(
        [_finding(A004, "签署", "major", "已确认签字齐全。")], todos,
    )["items"][0]
    assert row["needs_confirmation"] is False


def test_check_item_rows_ignores_compliant_and_missing_name():
    todos = [_todo(A004, _items("投标函盖章"))]
    findings = [
        _finding(A004, "投标函盖章", "minor", "合规", is_compliant=True),
        _finding(A004, None, "critical", "无检查项名。", requirement_key="req_777"),
    ]
    checklist = build_check_item_rows(findings, todos)
    assert checklist["stats"]["total"] == 1
    assert checklist["items"][0]["check_item"] == "未命名检查项"
    assert checklist["items"][0]["title"] == "无检查项名"


def test_check_item_rows_empty():
    checklist = build_check_item_rows([], [])
    assert checklist == {
        "mode": "check_item", "rule_modes": {}, "degraded": [],
        "stats": {"total": 0, "critical": 0, "major": 0, "minor": 0,
                  "rejection_related": 0, "needs_confirmation": 0, "grouped_duplicates": 0,
                  "hints": 0},
        "items": [],
    }


# ---------------------------------------------------------------------------
# 页码解析（utils/review_report_md）：5 个回归用例 + 说明行识别
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "page_section, expected_page, expected_lines",
    [
        # 回归 1：页码全写"未知"——旧实现取到条目序号 1
        ("- 不符合项1：未知", None, [("不符合项", 1, [])]),
        # 回归 2：真实页码在标号后面——旧实现存成 1
        ("- 不符合项1：11\n- 不符合项2：16", 11, [("不符合项", 1, [11]), ("不符合项", 2, [16])]),
        # 回归 3：行首是页码，括号里是说明
        ("10（不符合项1、不符合项2 均位于…目录标注第 10 页）", 10, [("", None, [10])]),
        # 回归 4：多页斜线分隔
        ("53 / 9", 53, [("", None, [53, 9])]),
        # 回归 5：没有页码段
        (None, None, []),
    ],
)
def test_parse_page_section_regressions(page_section, expected_page, expected_lines):
    from backend.utils.review_report_md import parse_page_number, parse_page_section

    lines = parse_page_section(page_section)
    assert [(p.label, p.index, p.pages) for p in lines] == expected_lines
    assert parse_page_number(page_section) == expected_page


@pytest.mark.parametrize(
    "line, pages",
    [
        ("第 12 页", [12]),
        ("12页", [12]),
        ("P12", [12]),
        ("p. 12", [12]),
        ("页码：12", [12]),
        ("- 6 / 6 / 6", [6]),                 # 三份材料都在第 6 页：去重
        ("第12-15页", [12, 15]),
        ("- 不符合项1：第12页、第13页", [12, 13]),
        ("- 不符合项1：12 / 13", [12, 13]),
        ("1. 12", [12]),                      # 编号列表里的页码
        ("- 未知", []),
        ("- 不符合项1：", []),
        ("见投标函落款", []),
        ("共 3 处不符合", []),                # "3 处"不是页码
        ("投标函第3页：盖章缺失", [3]),        # 标号形态误配时明确页码仍取到
    ],
)
def test_parse_page_line_forms(line, pages):
    from backend.utils.review_report_md import parse_page_line

    assert parse_page_line(line).pages == pages


def test_parse_md_findings_no_longer_stores_label_index_as_page():
    """经 BidReviewAgent._parse_md_findings：标号式多问题检查项的 location_page 取真实页码."""
    from backend.agent.bid_review_agent import BidReviewAgent

    md = (
        "## 检查项1: 集中列出否决条款的响应检查\n\n"
        "### 招标书要求\n须响应全部否决条款。\n\n"
        "### 投标文件内容\n承诺书未盖章。\n\n"
        "### 不符合项说明\n- 不符合项1：4 份承诺书未加盖公章\n- 不符合项2：承诺函III未响应第5条\n\n"
        "### 严重程度\ncritical\n\n"
        "### 页码\n- 不符合项1：未知\n- 不符合项2：16\n\n"
        "### 整改建议\n- 不符合项1：补盖公章\n- 不符合项2：补写响应\n\n"
        "## 检查项2: 分散否决条款检查\n\n"
        "### 招标书要求\n逐条响应。\n\n"
        "### 不符合项说明\n响应函落款空白。\n\n"
        "### 严重程度\nmajor\n\n"
        "### 页码\n- 不符合项1：11\n\n"
        "### 整改建议\n补签。\n"
    )
    import tempfile

    with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
        f.write("# Test Rule\n检查规则内容")
        agent = BidReviewAgent(
            project_id="p", tender_doc_path="/tmp/t.md", bid_doc_path="/tmp/b.md",
            user_id="u", rule_doc_path=f.name, max_steps=5,
        )
    findings = agent._parse_md_findings(md)
    assert findings[0]["check_item_name"] == "集中列出否决条款的响应检查"
    assert findings[0]["location_page"] == 16          # 旧实现 = 1（标号序号）
    assert findings[1]["location_page"] == 11          # 旧实现 = 1


def test_detect_issue_lines_label_numbered_bullet_and_table():
    from backend.utils.review_report_md import detect_issue_lines, numbered_lines, tag_lines

    # 标号式（A009 样）
    labeled = "存在以下不符合项：\n- 不符合项1：承诺书I未盖章\n- 不符合项2：承诺函III未响应\n补充说明文字。"
    assert [(i.line_no, i.kind, i.index) for i in detect_issue_lines(labeled)] == [
        (2, "label", 1), (3, "label", 2),
    ]
    # 编号式（D001 样）：`1.` / `1、` / `1)` / `（1）`
    numbered = (
        "经逐项核对：\n1. 业绩二名称与合同不一致\n2、业绩五缺少订单\n3) 业绩三签订时间不符\n（1）另有一处金额不符\n"
        "1.5 倍行距不满足要求不是编号项\n2024.5 签订的合同也不是\n"
    )
    assert [(i.line_no, i.kind, i.index) for i in detect_issue_lines(numbered)] == [
        (2, "numbered", 1), (3, "numbered", 2), (4, "numbered", 3), (5, "numbered", 1),
    ]
    # 要点式 + 缩进子要点 + 表格行
    bulleted = (
        "- 投标函未盖章\n  - 子要点：法人章缺失\n* 报价大小写不一致\n• 签署日期空白\n"
        "| 序号 | 问题 |\n|---|---|\n| 1 | 表格里的不算 |\n### 小标题不算\n---\n普通段落不算\n"
    )
    assert [(i.line_no, i.kind) for i in detect_issue_lines(bulleted)] == [
        (1, "bullet"), (3, "bullet"), (4, "bullet"),     # 第 2 行是缩进 2 格的子要点，不算
    ]
    # 行号口径：非空行连续编号，空行不占号；[Ln] 标记与 detect 一致
    text = "第一行\n\n第三行\n  \n第五行"
    assert numbered_lines(text) == [(1, "第一行"), (2, "第三行"), (3, "第五行")]
    assert tag_lines(text) == "[L1] 第一行\n[L2] 第三行\n[L3] 第五行"


def test_detect_issue_lines_empty_or_none():
    from backend.utils.review_report_md import detect_issue_lines

    assert detect_issue_lines(None) == []
    assert detect_issue_lines("   \n\n") == []
    assert detect_issue_lines("| a | b |\n|---|---|") == []


# ---------------------------------------------------------------------------
# A 原子化：校验 / 规则切分 / 兜底链
# ---------------------------------------------------------------------------

from backend.services.review_consolidation.atomize import (
    AtomizeValidation,
    apply_rule_cap,
    atomize_all,
    build_atomize_prompt,
    build_pack_block,
    build_pack_source,
    build_retry_hint,
    check_item_rows_for,
    chunk_sources,
    load_report_sections,
    match_sections,
    resolve_pack_rows,
    rule_split_rows,
    validate_atomize_output,
)
from backend.services.review_consolidation.common import (
    finalize_checklist,
    index_check_item_packs,
)
from backend.services.review_consolidation.llm import CallBudget, ConsolidationLlm
from backend.utils.review_report_md import split_check_item_sections

LABELED_EXPL = (
    "第5部分承诺书存在以下问题：\n"
    "- 不符合项1：承诺书I、承诺书II未加盖公章\n"
    "- 不符合项2：承诺函III未响应第5条否决条款\n"
    "- 不符合项3：授权委托书无法确认是否为原件"
)
LABELED_MD = (
    "## 检查项1: 集中列出否决条款的响应检查\n\n"
    "### 招标书要求\n须响应全部否决条款，未按要求签章的按无效投标处理。\n\n"
    "### 投标文件内容\n第5部分承诺书。\n\n"
    "### 不符合项说明\n" + LABELED_EXPL + "\n\n"
    "### 严重程度\ncritical\n\n"
    "### 页码\n- 不符合项1：57\n- 不符合项2：61\n- 不符合项3：未知\n\n"
    "### 整改建议\n- 不符合项1：在承诺书落款处补盖公章\n"
    "- 不符合项2：在承诺函III中补写第5条响应\n- 不符合项3：核对原件后重新扫描\n\n"
    "## 检查项2: 分散否决条款检查\n\n"
    "### 招标书要求\n逐条响应。\n\n"
    "### 不符合项说明\n响应函落款签署栏空白。\n\n"
    "### 严重程度\nmajor\n\n"
    "### 页码\n12\n\n"
    "### 整改建议\n补签。\n"
)


def _pack(rule, check_item, explanation, *, check_items=None, page=None, suggestion=None, sev="critical", **kw):
    todos = [_todo(rule, check_items or _items(check_item))]
    findings = [_finding(rule, check_item, sev, explanation, page=page, suggestion=suggestion, fid="f1", **kw)]
    return index_check_item_packs(findings, todos)[0]


def _sources(*packs, md=None):
    out = []
    for p in packs:
        p.sections = [s.text for s in match_sections(split_check_item_sections(md), p)] if md else []
        out.append(build_pack_source(p))
    return out


def _model_item(check_no=1, **over):
    """一条合法的模型输出行（覆盖 L2：承诺书未盖章）。"""
    item = {
        "check_no": check_no, "covers": ["L2"], "title": "承诺书未加盖公章",
        "problem": "承诺书I、承诺书II落款处未加盖公章。", "fix": "在承诺书落款处补盖公章",
        "fix_derived": False, "severity": "critical", "needs_confirmation": False,
        "confirm_reason": None, "basis": "未按要求签章的按无效投标处理",
        "location": {"doc": "第5部分 承诺书", "pages": [57], "location_text": "- 不符合项1：57"},
        "source_quote": "承诺书I、承诺书II未加盖公章",
    }
    item.update(over)
    return item


def _origins(rows):
    return [r["origin"] for r in rows]


class FakeClient:
    """脚本化假客户端：按调用顺序返回 content（或抛异常）；最后一个元素重复使用。"""

    def __init__(self, *script):
        self.script = list(script)
        self.prompts = []

    async def generate(self, messages=None, **kwargs):
        self.prompts.append(messages[-1].content)
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        return SimpleNamespace(content=item, usage=None)


def _llm(client, **kw):
    return ConsolidationLlm(client, use_rate_limiter=False, call_timeout=5, **kw)


def test_atomize_prompt_numbers_lines_and_caps_fields():
    pack = _pack(A009, "集中列出否决条款的响应检查", LABELED_EXPL, requirement="要" * 800, bid="标" * 1000)
    (src,) = _sources(pack)
    prompt = build_atomize_prompt([src])
    assert "[L1] 第5部分承诺书存在以下问题：" in prompt
    assert "[L4] - 不符合项3：授权委托书无法确认是否为原件" in prompt
    assert "### 检查项 1：集中列出否决条款的响应检查" in prompt
    assert len(src.requirement) == 501 and len(src.bid_content) == 801   # 截断带省略号
    assert src.truncated is False


def test_atomize_input_truncates_oversized_explanation():
    pack = _pack(A009, "集中列出否决条款的响应检查", "说明" * 8000)
    (src,) = _sources(pack)
    assert src.truncated is True and len(build_atomize_prompt([src])) < 9000 + 1800


def test_atomize_input_prefers_report_md_sections():
    # 库字段里说明很短、没有页码；md 小节里有完整说明和逐条页码 → 以 md 为准
    pack = _pack(A009, "集中列出否决条款的响应检查", "承诺书未盖章。", page=1)
    (src,) = _sources(pack, md=LABELED_MD)
    assert src.explanation == LABELED_EXPL
    assert "- 不符合项1：57" in src.page_text
    assert "补盖公章" in src.suggestion
    # 名称改写（补字）也能对上小节
    pack2 = _pack(A009, "集中列出否决条款的响应检查（完整）", "x",
                  check_items=_items("集中列出否决条款的响应检查"))
    assert [s.no for s in match_sections(split_check_item_sections(LABELED_MD), pack2)] == [1]
    # 没有分报告（7 天后已归档）→ 用库字段
    (db,) = _sources(pack)
    assert db.explanation == "承诺书未盖章。" and db.page_text == "第 1 页"


def test_chunk_sources_splits_by_check_item_over_limit():
    names = [f"检查项{i}" for i in range(1, 6)]
    packs = [
        _pack(A009, n, f"问题{i}。" + "说明文字" * 700, check_items=_items(*names))
        for i, n in enumerate(names, start=1)
    ]
    chunks = chunk_sources(_sources(*packs))
    assert len(chunks) == 2                              # 约 2950 字/项：3 + 2 分两批
    assert sum(len(c) for c in chunks) == 5
    assert all(sum(len(build_pack_block(s)) for s in c) <= 9000 for c in chunks)
    assert sum(len(build_pack_block(s)) for s in chunks[0]) + len(build_pack_block(chunks[1][0])) > 9000


def test_validate_drops_rows_with_bad_quote_or_unknown_check():
    (src,) = _sources(_pack(A009, "集中列出否决条款的响应检查", LABELED_EXPL), md=LABELED_MD)
    parsed = {"items": [
        _model_item(),                                                   # 合法
        _model_item(99),                                                 # 检查项不属于本大类
        _model_item(1, source_quote="这句话在说明里根本不存在"),           # 引用对不上
        _model_item(1, source_quote="未加盖公章", title="太短", problem="引用太短"),   # <8 字
        _model_item(),                                                   # 重复
        "not-a-dict",
    ]}
    v = validate_atomize_output(parsed, [src])
    assert v.error is None and len(v.rows) == 1 and v.dropped == 5
    assert v.rows[0]["origin"] == "atomic" and v.rows[0]["covers"] == [2]
    # 顶层问题行 L2 / L3 / L4 里只覆盖了 L2
    assert v.missing_lines == {1: [3, 4]}


def test_validate_normalizes_quote_and_truncates_lengths():
    (src,) = _sources(_pack(A009, "集中列出否决条款的响应检查", LABELED_EXPL), md=LABELED_MD)
    parsed = {"items": [_model_item(
        1,
        source_quote="承诺书I、承诺书**II** 未加盖公章",      # 去标记/空白后是子串
        title="题" * 100, problem="问" * 700, fix="改" * 450, basis="据" * 200,
        location={"doc": "文" * 100, "pages": [57, 57, "61", 0, -3, "x"], "location_text": "文" * 200},
        severity="MAJOR", needs_confirmation=True, confirm_reason="需" * 200,
    )]}
    (row,) = validate_atomize_output(parsed, [src]).rows
    assert len(row["title"]) == 61 and row["title"].endswith("…")
    assert len(row["problem"]) == 601 and len(row["fix"]) == 401
    assert len(row["basis"]) == 121
    assert row["location"]["pages"] == [57, 61] and len(row["location"]["doc"]) == 81
    assert row["severity"] == "major" and row["needs_confirmation"] is True
    assert len(row["confirm_reason"]) == 121


@pytest.mark.parametrize("bad", [None, {"items": "x"}, {"items": {}}, [1, 2], {"foo": 1}])
def test_validate_structural_errors(bad):
    (src,) = _sources(_pack(A009, "集中列出否决条款的响应检查", LABELED_EXPL))
    v = validate_atomize_output(bad, [src])
    assert v.error is not None and v.rows == []


def test_validate_infers_fix_derived_and_confirmation():
    (src,) = _sources(_pack(A009, "集中列出否决条款的响应检查", LABELED_EXPL), md=LABELED_MD)
    copied = _model_item(fix="在承诺书落款处补盖公章")
    del copied["fix_derived"]
    derived = _model_item(
        source_quote="承诺函III未响应第5条否决条款", title="承诺函III未响应", problem="承诺函III未响应第5条。",
        fix="重新出具承诺函并找法定代表人签字", covers=["L3"],
    )
    del derived["fix_derived"]
    pending = _model_item(
        source_quote="授权委托书无法确认是否为原件", title="原件待确认",
        problem="无法确认授权委托书是否为原件。", covers=["L4"],
    )
    rows = validate_atomize_output({"items": [copied, derived, pending]}, [src]).rows
    assert [r["fix_derived"] for r in rows] == [False, True, False]
    assert [r["needs_confirmation"] for r in rows] == [False, False, True]   # 关键词兜底
    assert rows[1]["covers"] == [3] and "L4" in build_retry_hint(
        validate_atomize_output({"items": [copied]}, [src]), [src]
    )
    assert build_retry_hint(AtomizeValidation(), [src]) == ""


def test_rule_split_aligns_pages_and_fix_by_label():
    (src,) = _sources(_pack(A009, "集中列出否决条款的响应检查", LABELED_EXPL), md=LABELED_MD)
    rows = rule_split_rows(src)
    assert _origins(rows) == ["rule_split"] * 3
    assert [r["title"] for r in rows] == [
        "承诺书I、承诺书II未加盖公章", "承诺函III未响应第5条否决条款", "授权委托书无法确认是否为原件",
    ]
    assert [r["location"]["pages"] for r in rows] == [[57], [61], []]      # "未知" → 空
    assert rows[0]["fix"] == "在承诺书落款处补盖公章" and rows[2]["fix"] == "核对原件后重新扫描"
    assert rows[2]["needs_confirmation"] is True and rows[0]["parent_suggestion"] is None
    assert rows[0]["source_quote"] == "- 不符合项1：承诺书I、承诺书II未加盖公章"


def test_rule_split_unaligned_keeps_parent_suggestion():
    (src,) = _sources(_pack(A009, "集中列出否决条款的响应检查", LABELED_EXPL,
                            suggestion="请逐项核对并补正上述问题。"))
    rows = rule_split_rows(src)
    assert all(r["fix"] == "" for r in rows)
    assert all(r["parent_suggestion"] == "请逐项核对并补正上述问题。" for r in rows)
    assert all(r["location"]["pages"] == [] for r in rows)


def test_rule_split_numbered_issues_align_positionally():
    expl = "经核对：\n1. 业绩二名称与合同不一致\n2、业绩五缺少订单扫描件"
    (src,) = _sources(_pack("D001 业绩得分检查.md", "业绩核对", expl, sev="major"))
    src.page_text, src.suggestion = "88\n92", "- 以合同为准更正汇总表\n- 补齐订单凭证"
    rows = rule_split_rows(src)
    assert [(r["location"]["pages"], r["fix"]) for r in rows] == [
        ([88], "以合同为准更正汇总表"), ([92], "补齐订单凭证"),
    ]
    assert all(r["severity"] is None for r in rows)


def test_rule_split_single_multi_page_line_expands():
    (src,) = _sources(_pack(A004, "投标函检查", "- 投标函未盖章\n- 报价大小写不一致"))
    src.page_text = "3 / 5"
    assert [r["location"]["pages"] for r in rule_split_rows(src)] == [[3], [5]]


def test_check_item_rows_when_no_issue_lines():
    (src,) = _sources(_pack(A004, "投标函盖章", "投标函未加盖法人章。", page=3, suggestion="补盖法人章"))
    assert rule_split_rows(src) == []
    (row,) = check_item_rows_for(src)
    assert row["origin"] == "check_item" and row["title"] == "投标函未加盖法人章"
    assert row["location"]["pages"] == [3] and row["fix"] == "补盖法人章"


def test_resolve_pack_pads_missing_lines_and_caps_rows():
    (src,) = _sources(_pack(A009, "集中列出否决条款的响应检查", LABELED_EXPL), md=LABELED_MD)
    rows, notes = resolve_pack_rows(src, validate_atomize_output({"items": [_model_item()]}, [src]))
    assert _origins(rows) == ["atomic", "rule_split", "rule_split"]
    assert [r["covers"] for r in rows] == [[2], [3], [4]]
    assert len(notes) == 1 and "补行" in notes[0]
    # 调用彻底失败 → 整包规则切分；说明里没有条目 → 检查项一行
    assert _origins(resolve_pack_rows(src, None)[0]) == ["rule_split"] * 3
    (single,) = _sources(_pack(A004, "投标函盖章", "投标函未加盖法人章。"))
    assert _origins(resolve_pack_rows(single, None)[0]) == ["check_item"]


def test_resolve_pack_enforces_forty_row_cap():
    lines = [f"{i}. 问题说明文字第{i}项存在不符合情况" for i in range(1, 46)]
    (src,) = _sources(_pack(A004, "投标函盖章", "\n".join(lines)))
    big = {"items": [
        _model_item(1, source_quote=f"问题说明文字第{i}项存在不符合情况",
                    title=f"标题{i}", problem=f"说明{i}", covers=[f"L{i}"])
        for i in range(1, 46)
    ]}
    rows, notes = resolve_pack_rows(src, validate_atomize_output(big, [src]))
    assert len(rows) == 40                                  # 45 条 > 40：规则切分后仍超，硬截断
    assert "超过上限" in notes[0] and "其余 5 条" in notes[1]


PARENT_PAGE_EXPL = (
    "1. 评分索引表落款签署栏空白。\n"
    "2. 技术偏离表落款签署栏空白。\n"
    "3. 售后服务承诺函落款签署栏空白。"
)


def _parent_page_items():
    """模型按【页码】「第 1 页」给三行都填了 1（位置文本有三种写法）。"""
    specs = [
        ("评分索引表落款签署栏空白", "s1 评分索引表", "1"),
        ("技术偏离表落款签署栏空白", "s118 技术偏离表", "第 1 页"),
        ("售后服务承诺函落款签署栏空白", "s332 售后服务承诺函", "1（落款处）"),
    ]
    return [
        _model_item(1, covers=[f"L{i}"], source_quote=q, title=q, problem=q,
                    location={"doc": doc, "pages": [1], "location_text": text})
        for i, (q, doc, text) in enumerate(specs, 1)
    ]


def test_parent_location_page_is_not_copied_onto_split_rows():
    """子代理给的是整个检查项的一个页码：检查项拆成多行后各行的页码按未知处理（2026-11-29 预发布任务 A：
    A001 检查项 1 的 location_page=1，拆出的 13 行从 s1 到 s343 全部显示在第 1 页）."""
    pack = _pack("A001 检查投标文件填写完整性", "投标文件填写完整性", PARENT_PAGE_EXPL, page=1)
    (src,) = _sources(pack)
    assert src.page_from_parent is True and src.page_text == "第 1 页"
    rows, notes = resolve_pack_rows(src, validate_atomize_output({"items": _parent_page_items()}, [src]))
    assert _origins(rows) == ["atomic"] * 3 and not notes
    assert [r["location"]["pages"] for r in rows] == [[], [], []]
    # 位置文本只写了页码的清掉；带了别的信息（「1（落款处）」）的留着；章节名照旧
    assert [r["location"]["location_text"] for r in rows] == ["", "", "1（落款处）"]
    assert [r["location"]["doc"] for r in rows] == ["s1 评分索引表", "s118 技术偏离表", "s332 售后服务承诺函"]
    # 调用失败走规则切分：页码只有一行、问题有三行，数量对不上本来就不对齐——同样没有页码
    rows, notes = resolve_pack_rows(src, None)
    assert _origins(rows) == ["rule_split"] * 3 and not any(r["location"]["pages"] for r in rows)
    (single,) = _sources(_pack(A004, "投标函盖章", "投标函未加盖法人章。", page=1))
    (row,) = resolve_pack_rows(single, None)[0]
    assert row["location"]["pages"] == [1]


def test_parent_page_rule_only_applies_when_page_comes_from_the_finding():
    """分报告里有逐条页码的检查项不受影响（哪怕明细同时带了 location_page）：页码行与问题行按标号对齐."""
    (src,) = _sources(_pack(A009, "集中列出否决条款的响应检查", LABELED_EXPL, page=1), md=LABELED_MD)
    assert src.page_from_parent is False and "不符合项1：57" in src.page_text
    items = [
        _model_item(1, location={"doc": "第5部分 承诺书", "pages": [57], "location_text": "- 不符合项1：57"}),
        _model_item(1, covers=["L3"], source_quote="承诺函III未响应第5条否决条款", title="承诺函III未响应第5条",
                    problem="承诺函III未响应第5条否决条款",
                    location={"doc": "第5部分 承诺函", "pages": [61], "location_text": "- 不符合项2：61"}),
        _model_item(1, covers=["L4"], source_quote="授权委托书无法确认是否为原件", title="授权委托书原件待核对",
                    problem="授权委托书无法确认是否为原件",
                    location={"doc": "授权委托书", "pages": [], "location_text": "- 不符合项3：未知"}),
    ]
    rows, notes = resolve_pack_rows(src, validate_atomize_output({"items": items}, [src]))
    assert _origins(rows) == ["atomic"] * 3 and not notes
    assert [r["location"]["pages"] for r in rows] == [[57], [61], []]


def test_apply_rule_cap_demotes_from_last_check_item():
    def _synthetic(n, origin):
        return [dict(_model_item(1, title=f"t{i}", problem=f"p{i}"), origin=origin, covers=[])
                for i in range(n)]

    s1 = _sources(_pack(A009, "检查一", LABELED_EXPL))[0]
    s2 = _sources(_pack(A009, "检查二", LABELED_EXPL, check_items=_items("检查一", "检查二")))[0]
    # 两个检查项各 80 行原子化 = 160 > 150：最后一个降级为规则切分（3 行）后 = 83
    out, notes = apply_rule_cap([(s1, _synthetic(80, "atomic")), (s2, _synthetic(80, "atomic"))])
    assert sum(len(r) for _, r in out) == 83 and len(out[0][1]) == 80
    assert _origins(out[1][1]) == ["rule_split"] * 3 and "150" in notes[0]

    # 五个检查项各 40 行规则切分 = 200 > 150：从最后一个起降级为检查项一行，直到 150 以内
    long_expl = "\n".join(f"- 问题{i}" for i in range(1, 41))
    names = [f"检查项{i}" for i in range(1, 6)]
    srcs = _sources(*[_pack(A009, n, long_expl, check_items=_items(*names)) for n in names])
    out, notes = apply_rule_cap([(s, _synthetic(40, "rule_split")) for s in srcs])
    assert [len(r) for _, r in out] == [40, 40, 40, 1, 1]
    assert _origins(out[4][1]) == ["check_item"] and notes


def test_fallback_chain_invalid_json_then_rule_split_then_check_item():
    # 同一大类三个检查项：标号式（3 条）、无条目（1 条）、要点式（2 条）
    todos = [_todo(A009, _items("集中列出否决条款的响应检查", "单条问题", "要点式"))]
    findings = [
        _finding(A009, "集中列出否决条款的响应检查", "critical", LABELED_EXPL, fid="f1"),
        _finding(A009, "单条问题", "major", "投标函未加盖法人章。", fid="f2"),
        _finding(A009, "要点式", "minor", "- 投标函未盖章\n- 报价大小写不一致", fid="f3"),
    ]
    packs = index_check_item_packs(findings, todos)
    client = FakeClient("这不是 JSON", "```json\n{\"items\": \"x\"}\n```")
    result = asyncio.run(atomize_all(packs, llm=_llm(client), budget=None))
    assert len(client.prompts) == 2                            # 首次 + 纠正重试一次
    checklist = finalize_checklist(result.rows, degraded=result.degraded)
    assert checklist["mode"] == "check_item" and checklist["rule_modes"] == {"A009": "rule_split"}
    # 排序：等级降序 → 检查项序号
    assert [r["key"] for r in checklist["items"]] == [
        "A009-01-01", "A009-01-02", "A009-01-03", "A009-02-01", "A009-03-01", "A009-03-02",
    ]
    assert _origins(checklist["items"]) == ["rule_split"] * 3 + ["check_item", "rule_split", "rule_split"]
    assert all(r["severity_inherited"] for r in checklist["items"])
    assert [r["severity"] for r in checklist["items"]] == ["critical"] * 3 + ["major", "minor", "minor"]
    assert any("输出非法" in d for d in result.degraded)
    assert result.degraded[0].startswith("A009 明确否决条款检查：")


def test_fallback_chain_client_error_then_budget_exhausted():
    todos = [_todo(A004, _items("投标函盖章", "报价一致性"))]
    findings = [
        _finding(A004, "投标函盖章", "critical", "1. 投标函未加盖公章\n2. 法定代表人章缺失", fid="f1"),
        _finding(A004, "报价一致性", "major", "金额大小写不一致。", fid="f2"),
    ]
    packs = index_check_item_packs(findings, todos)
    client = FakeClient(RuntimeError("boom"))
    result = asyncio.run(atomize_all(packs, llm=_llm(client), budget=None))
    assert _origins(result.rows) == ["rule_split", "rule_split", "check_item"]
    assert any("调用失败" in d for d in result.degraded)

    # 预算已耗尽：一次调用都不发，直接兜底
    client = FakeClient('{"items": []}')
    result = asyncio.run(atomize_all(packs, llm=_llm(client), budget=CallBudget(0)))
    assert client.prompts == []
    assert _origins(result.rows) == ["rule_split", "rule_split", "check_item"]
    assert any("预算耗尽" in d for d in result.degraded)


def test_atomize_all_valid_output_retry_pads_missing_lines():
    todos = [_todo(A009, _items("集中列出否决条款的响应检查"))]
    packs = index_check_item_packs(
        [_finding(A009, "集中列出否决条款的响应检查", "critical", LABELED_EXPL, fid="f1")], todos,
    )
    second = _model_item(
        covers=["L3"], title="承诺函III未响应第5条", problem="承诺函III未响应。",
        fix="补写第5条响应", severity="major",
        location={"doc": "承诺函III", "pages": [61], "location_text": "- 不符合项2：61"},
        source_quote="承诺函III未响应第5条否决条款",
    )
    third = _model_item(
        covers=["L4"], title="授权委托书原件待确认", problem="无法确认授权委托书是否为原件。",
        fix="核对原件", severity=None, needs_confirmation=True, confirm_reason="需人工核对原件",
        source_quote="授权委托书无法确认是否为原件",
    )
    client = FakeClient(json.dumps({"items": [_model_item()]}, ensure_ascii=False),
                        json.dumps({"items": [_model_item(), second, third]}, ensure_ascii=False))
    result = asyncio.run(atomize_all(packs, llm=_llm(client), budget=CallBudget(30)))
    assert len(client.prompts) == 2 and "L3" in client.prompts[1] and "L4" in client.prompts[1]
    checklist = finalize_checklist(result.rows, degraded=result.degraded)
    assert checklist["mode"] == "atomic" and checklist["degraded"] == []
    rows = checklist["items"]
    # 行键按检查项内的说明行序（L2 / L3 / L4）分配；展示顺序另按等级排（第 3 行继承 critical）
    assert [r["key"] for r in rows] == ["A009-01-01", "A009-01-03", "A009-01-02"]
    assert [r["title"] for r in rows] == ["承诺书未加盖公章", "授权委托书原件待确认", "承诺函III未响应第5条"]
    assert [r["severity"] for r in rows] == ["critical", "critical", "major"]
    assert [r["severity_inherited"] for r in rows] == [False, True, False]
    assert rows[1]["needs_confirmation"] and rows[1]["confirm_reason"] == "需人工核对原件"
    assert rows[0]["location"] == {"doc": "第5部分 承诺书", "pages": [57], "location_text": "- 不符合项1：57"}
    assert rows[0]["source_finding_id"] == "f1"
    assert rows[0]["check_item"] == "集中列出否决条款的响应检查" and rows[0]["check_no"] == 1


def test_atomize_all_md_backed_rows_carry_real_pages():
    todos = [_todo(A009, _items("集中列出否决条款的响应检查", "分散否决条款检查"))]
    findings = [
        _finding(A009, "集中列出否决条款的响应检查", "critical", "库里的说明", page=1, fid="f1"),
        _finding(A009, "分散否决条款检查", "major", "响应函落款签署栏空白。", page=12, fid="f2"),
    ]
    packs = index_check_item_packs(findings, todos)
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
        fh.write(LABELED_MD)
        path = fh.name
    try:
        md = load_report_sections(path)
        assert [s.no for s in md] == [1, 2] and load_report_sections(path + ".missing") == []
        client = FakeClient("not json")
        result = asyncio.run(atomize_all(packs, llm=_llm(client), budget=None, md_by_rule={A009: md}))
    finally:
        os.unlink(path)
    rows = finalize_checklist(result.rows, degraded=result.degraded)["items"]
    assert [r["key"] for r in rows] == ["A009-01-01", "A009-01-02", "A009-01-03", "A009-02-01"]
    # 页码来自 md 页码段：57、61、"未知"；库字段里存错的 1 不再出现
    assert [r["location"]["pages"] for r in rows] == [[57], [61], [], [12]]


def test_detect_issue_lines_demotes_bullets_when_structured_and_keeps_sub_points():
    """标号式 / 编号式后面跟的要点式是子要点（要求 / 响应情况 / 原因），跟着所属问题走."""
    from backend.utils.review_report_md import detect_issue_lines

    expl = (
        "第5部分承诺书存在以下问题：\n"
        "**不符合项1：供应商的资格声明未由供应商代表签字**\n"
        "- 否决项要求内容：招标文件第二章 14.2.1 规定……\n"
        "- 响应情况：资格审查资料 2.2 供应商的资格声明落款为空\n"
        "- 不符合要求的原因：该声明函是实质性文件\n"
        "**不符合项2：详细报价书未签章**\n"
        "- 响应情况：报价书落款处无签章\n"
        "- 原因：未加盖公章"
    )
    issues = detect_issue_lines(expl)
    assert [(i.line_no, i.kind, i.index) for i in issues] == [(2, "label", 1), (6, "label", 2)]
    assert [n for n, _ in issues[0].sub_lines] == [3, 4, 5]
    assert [n for n, _ in issues[1].sub_lines] == [7, 8]
    assert issues[1].sub_lines[0][1] == "- 响应情况：报价书落款处无签章"
    # 只有要点式时，要点仍是顶层问题行（要点式检查项的原口径不变）
    bullets = detect_issue_lines("- 投标函未盖章\n- 报价大小写不一致")
    assert [(i.line_no, i.kind) for i in bullets] == [(1, "bullet"), (2, "bullet")]
    # 引言要点（前面没有任何问题行）丢弃，不报错
    (only,) = detect_issue_lines("- 核对范围：业绩表 6 项\n1. 业绩表缺金额")
    assert only.line_no == 2 and only.sub_lines == []


@pytest.mark.parametrize(
    "line, non_issue",
    [
        ("**不符合项：无**。投标文件已提供项目团队介绍章节", True),
        ("**未发现构成“实质性否决”的情形：** 资格证明文件齐全", True),
        ("3. 未发现项目负责人相关的废标情形：已设负责人", True),
        ("4. 证件有效期本身合规，不构成不符合项。", True),
        ("2. **提示项（不构成不符合项，minor）**：未附在职／社保佐证", True),
        ("5. 本商务文件中不存在报价金额不一致的问题", True),
        ("1. 已满足项：缴费单位名称与投标人名称一致", True),
        # 先说问题再转折的仍是问题行
        ("1. **存在否决条款响应不符合要求的情形，但均属形式性缺陷，未发现实质性偏离。** 具体为……", False),
        ("2. 承诺函未作出“不存在上述情形”的肯定性承诺，文义反向。", False),
        ("**不符合项 1（关键）：未提供质量管理体系认证证书及认监委查询截图，损失 3 分。**", False),
        ("2. **不符合项一（对应 5.4.1）**：投标文件中声明函未签字", False),
        ("1. 集中列出的资格类否决条款（资格要求1)~9)）：响应完整、无遗漏", False),   # 措辞不在行首，不冒险判
    ],
)
def test_is_non_issue_line(line, non_issue):
    from backend.utils.review_report_md import detect_issue_lines, is_non_issue_line

    assert is_non_issue_line(line) is non_issue
    # 规范的编号行：判为非问题的不再算问题行；其余仍是问题行
    assert (len(detect_issue_lines(line)) == 0) is non_issue


def test_rule_split_row_carries_sub_points():
    from backend.utils.review_report_md import split_check_item_sections

    md = (
        "## 检查项1: 集中列出否决条款的响应检查\n\n### 招标书要求\n须响应。\n\n"
        "### 不符合项说明\n"
        "**不符合项1：资格声明未签字**\n- 响应情况：资格声明落款为空\n- 原因：缺少签字\n"
        "**不符合项2：详细报价书未签章**\n- 原因：未加盖公章\n\n"
        "### 严重程度\ncritical\n\n### 页码\n- 不符合项1：5\n- 不符合项2：4\n\n"
        "### 整改建议\n- 不符合项1：补签\n- 不符合项2：补盖章\n"
    )
    pack = _pack(A009, "集中列出否决条款的响应检查", "x")
    (src,) = _sources(pack, md=md)
    rows = rule_split_rows(src)
    assert len(rows) == 2                                   # 子要点不单独成行
    assert rows[0]["covers"] == [1, 2, 3] and rows[1]["covers"] == [4, 5]   # 行号从说明正文起算
    assert rows[0]["problem"].startswith("**不符合项1：资格声明未签字**\n　　- 响应情况：资格声明落款为空")
    assert rows[0]["title"] == "资格声明未签字" and rows[0]["fix"] == "补签"
    assert rows[0]["location"]["pages"] == [5] and rows[1]["location"]["pages"] == [4]
    assert split_check_item_sections(md)[0].no == 1


# ---------------------------------------------------------------------------
# B 归组：校验 / 主行 / 排序布局
# ---------------------------------------------------------------------------

from backend.services.review_consolidation.grouping import (
    apply_groups,
    build_group_prompt,
    group_items,
    pre_group,
    validate_groups,
)


def _gkey(key, code, sev="major", title=None, doc="", pages=None, primary=True):
    return {
        "key": key, "seq": None, "origin": "atomic", "severity": sev, "severity_inherited": False,
        "rejection_related": False, "needs_confirmation": False, "confirm_reason": None,
        "title": title or f"问题{key}", "problem": "说明", "fix": "", "fix_derived": False, "basis": "",
        "location": {"doc": doc, "pages": pages or [], "location_text": ""}, "rule_code": code,
        "rule_name": code, "check_item": "检查项", "check_no": 1, "source_finding_id": None,
        "source_quote": "", "score_refs": [], "group_id": None, "group_primary": primary, "group_size": 1,
        "_unit": (code, key),
    }


def test_group_validate_drops_unknown_single_rule_and_oversized():
    rows = [_gkey(f"A001-0{i}-01", "A001", "minor") for i in range(1, 8)] + [
        _gkey("A009-01-01", "A009", "critical"), _gkey("A009-02-01", "A009", "minor"),
    ]
    index = {r["key"]: r for r in rows}
    taken: set[str] = set()
    out = validate_groups([
        ["A001-01-01", "A009-01-01"],                 # 合法
        ["A001-02-01", "NOPE"],                        # 未知行键 → 只剩 1 行 → 丢弃
        ["A009-01-01", "A009-02-01"],                  # 同一大类 → 丢弃
        ["A001-02-01", "A001-03-01", "A001-04-01", "A001-05-01", "A001-06-01", "A001-07-01", "A009-02-01"],  # 7 行 → 丢弃
        ["A001-03-01", "A009-01-01"],                  # A009-01-01 已在别的组 → 只剩 1 行 → 丢弃
        "not-a-list", None,
    ], index, taken)
    assert out == [["A001-01-01", "A009-01-01"]]
    assert taken == {"A001-01-01", "A009-01-01"}
    assert validate_groups("x", index, set()) == [] and validate_groups(None, index, set()) == []


def test_apply_groups_marks_primary_and_keeps_every_row():
    rows = [
        _gkey("A001-01-01", "A001", "major"),
        _gkey("A004-01-01", "A004", "critical", title="投标函未盖章"),
        _gkey("A001-02-01", "A001", "critical", title="投标函未盖章"),
        _gkey("B001-01-01", "B001", "minor"),
    ]
    assert apply_groups(rows, [["A001-01-01", "A004-01-01", "B001-01-01"]]) == 1
    assert len(rows) == 4                                   # 只标记不删除
    assert all(r["group_id"] == "G1" and r["group_size"] == 3 for r in (rows[0], rows[1], rows[3]))
    assert rows[2]["group_id"] is None and rows[2]["group_size"] == 1     # 不在组里的行不受影响
    # 主行 = 等级最高者（A004 critical），其余 group_primary=False
    assert [r["group_primary"] for r in rows] == [False, True, True, False]


def test_grouped_layout_members_follow_primary_and_stats():
    rows = [
        _gkey("A001-01-01", "A001", "major", title="投标函签章不全"),
        _gkey("A004-01-01", "A004", "critical", title="投标函未盖章"),
        _gkey("A009-01-01", "A009", "critical", title="承诺函未响应"),
        _gkey("D001-01-01", "D001", "major", title="业绩名称不一致"),
    ]
    rows[2]["rejection_related"] = True                      # A009 规则直接涉废标 → 排在同等级最前
    apply_groups(rows, [["A004-01-01", "A001-01-01"]])
    checklist = finalize_checklist(rows, degraded=[])
    # 排序：A009（规则直接涉废标）→ A004 主行 + 同组 A001 紧随 → D001
    assert [r["key"] for r in checklist["items"]] == ["A009-01-01", "A004-01-01", "A001-01-01", "D001-01-01"]
    assert [r["seq"] for r in checklist["items"]] == [1, 2, None, 3]
    assert checklist["stats"] == {
        "total": 3, "critical": 2, "major": 1, "minor": 0,
        "rejection_related": 1, "needs_confirmation": 0, "grouped_duplicates": 1,
        "hints": 0,
    }
    # 行键在归组前后一致（assign_keys 幂等），四行一行不少
    assert sorted(r["key"] for r in checklist["items"]) == [
        "A001-01-01", "A004-01-01", "A009-01-01", "D001-01-01",
    ]


def test_pre_group_requires_identical_doc_pages_title_across_rules():
    rows = [
        _gkey("A001-01-01", "A001", title="投标函未盖章", doc="投标函", pages=[3]),
        _gkey("A004-01-01", "A004", title="**投标函** 未盖章", doc="投标函 ", pages=[3]),
        _gkey("A004-02-01", "A004", title="投标函未盖章", doc="投标函", pages=[3]),   # 同大类不预归组
        _gkey("B001-01-01", "B001", title="", doc="投标函", pages=[3]),               # 无标题不预归组
    ]
    assert pre_group(rows) == [["A001-01-01", "A004-01-01"]]
    index = {r["key"]: r for r in rows}
    assert validate_groups(pre_group(rows), index, set()) == [["A001-01-01", "A004-01-01"]]


def test_group_items_prompt_table_and_llm_failure():
    rows = [_gkey("A001-01-01", "A001", title="投标函未盖章", doc="投标函", pages=[3, 5]),
            _gkey("A004-01-01", "A004", title="报价大小写不一致")]
    prompt = build_group_prompt(rows)
    assert "A001-01-01 | A001 | 投标函未盖章 | 投标函 | 3,5" in prompt
    assert "A004-01-01 | A004 | 报价大小写不一致 |  | " in prompt
    client = FakeClient("不是 JSON")
    assert asyncio.run(group_items([dict(r) for r in rows], llm=_llm(client))) == 0
    assert len(client.prompts) == 1                       # 归组失败不重试，直接不归组
    # 模型给组合法输出
    client = FakeClient('{"groups": [["A001-01-01", "A004-01-01"], ["A004-01-01", "X"]]}')
    work = [dict(r) for r in rows]
    assert asyncio.run(group_items(work, llm=_llm(client))) == 1
    assert [r["group_primary"] for r in work] == [True, False]
    # 不足 2 行不调用
    client = FakeClient("{}")
    assert asyncio.run(group_items(work[:1], llm=_llm(client))) == 0 and client.prompts == []


def test_group_validate_allows_summary_restatement_within_rule():
    detail = _gkey("A009-03-01", "A009", "major", title="关联关系披露缺失")
    summary = _gkey("A009-04-01", "A009", "major", title="关联关系披露缺失（对应 3-1）")
    summary["_summary"] = True
    other_detail = _gkey("A009-03-02", "A009", "major", title="证件编号不一致")
    summary2 = _gkey("A009-04-02", "A009", "minor", title="证件编号不一致（对应 3-2）")
    summary2["_summary"] = True
    rows = [detail, summary, other_detail, summary2]
    index = {r["key"]: r for r in rows}
    assert validate_groups([["A009-03-01", "A009-03-02"]], index, set()) == []       # 两条明细 → 仍丢弃
    assert validate_groups([["A009-04-01", "A009-04-02"]], index, set()) == []       # 只有汇总行 → 丢弃
    taken = set()
    assert validate_groups([["A009-04-01", "A009-03-01"]], index, taken) == [["A009-04-01", "A009-03-01"]]
    assert apply_groups(rows, [["A009-04-01", "A009-03-01"], ["A009-04-02", "A009-03-02"]]) == 2
    # 主行是明细行；汇总行折叠；输入表里带来源列
    assert [r["group_primary"] for r in rows] == [True, False, True, False]
    prompt = build_group_prompt(rows)
    assert "关联关系披露缺失（对应 3-1） |  |  | 汇总" in prompt
    assert "证件编号不一致 |  |  | 明细" in prompt


# ---------------------------------------------------------------------------
# C 评分表：台账定位 / 提取校验 / 对账校验 / 合计 / 兜底
# ---------------------------------------------------------------------------

from backend.services.review_consolidation.scoring import (  # noqa: E402
    build_evidence_text,
    build_ledger,
    build_score_evidence,
    category_table,
    compute_totals,
    locate_ledger,
    make_score_table,
    reconcile_scores,
    validate_ledger,
    validate_score_rows,
    write_back_score_refs,
)

TENDER_MD = (
    "# 某医院物业服务项目招标文件\n\n"
    "## 第一章 招标公告\n\n本项目共 1 个包。\n\n"
    "## 第三章 评分办法\n\n"
    "### 3.1 评分标准\n\n"
    "本项目采用综合评分法，满分 83 分，评分因素如下。\n\n"
    "- 商务分 13 分：企业业绩每个类似项目得 2 分，最高 13 分；须提供合同扫描件，否则不得分。\n\n"
    "- 技术分 70 分：技术方案 70 分，按评委打分；方案针对性强的酌情加分。\n\n"
    "- 评分依据以投标文件提供的证明材料为准，未提供的不得分。\n\n"
    "- 各评委独立打分后取算术平均值为最终得分，保留两位小数。\n\n"
    "- 得分汇总后按总分由高到低推荐中标候选人，总分相同者报价低者优先。\n\n"
    "![评分表](images/score_table.png)\n\n"
    "## 第四章 合同条款\n\n合同工期 1 年。\n"
)
NO_HEADING_MD = "招标文件正文……评分标准如下：每个业绩得 2 分。后续内容" + "。" * 4000


def test_locate_ledger_prefers_heading_and_fits_window():
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
        fh.write(TENDER_MD)
        path = fh.name
    try:
        loc = locate_ledger([("d1", "招标文件.pdf", path), ("d2", "补充公告.pdf", None)])
    finally:
        os.unlink(path)
    assert loc.tender_doc_ids == ["d1", "d2"]
    assert loc.sources == [{"doc": "招标文件.pdf", "section": "第三章 评分办法"}]
    assert "商务分 13 分" in loc.text and "技术分 70 分" in loc.text
    assert "合同工期" not in loc.text and "![" not in loc.text      # 到下一个同级标题为止、去图片引用


def test_locate_ledger_keyword_window_and_empty():
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
        fh.write(NO_HEADING_MD)
        path = fh.name
    try:
        loc = locate_ledger([("d1", "t.md", path)])
        assert "每个业绩得 2 分" in loc.text and loc.sources[0]["section"] == "评分关键词附近内容"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("全文没有评分内容。" * 50)
        assert locate_ledger([("d1", "t.md", path)]).text == ""
    finally:
        os.unlink(path)
    assert locate_ledger([]).text == "" and locate_ledger([("d1", "t.md", None)]).text == ""


def _ledger_items_text(full_business=13):
    return json.dumps({
        "found": True, "total_score": 83,
        "groups": [{"name": "商务分", "full_score": full_business}, {"name": "技术分", "full_score": 70}],
        "items": [
            {"no": "2", "group": "商务分", "title": "企业业绩", "full_score": 13,
             "criteria": "每个类似项目业绩得 2 分", "evidence": "企业业绩每个类似项目得 2 分"},
            {"no": "1", "group": "技术分", "title": "技术方案", "full_score": 70,
             "criteria": "按评委打分", "evidence": "技术方案 70 分，按评委打分"},
        ],
    }, ensure_ascii=False)


def test_validate_ledger_assigns_keys_and_checks_totals():
    text = "商务分 13 分：企业业绩每个类似项目得 2 分。技术分 70 分：技术方案 70 分，按评委打分。"
    v = validate_ledger(json.loads(_ledger_items_text()), text)
    assert v.error is None and v.balanced and v.dropped == 0
    assert [i["key"] for i in v.ledger["items"]] == ["S01", "S02"]      # 条目键由代码按台账顺序赋
    assert v.ledger["stated_total"] == 83 and v.ledger["balanced"] is True
    # 合计不平：条目 13+13=26 ≠ 大类满分 13
    bad = json.loads(_ledger_items_text())
    bad["items"].append(dict(bad["items"][0], title="企业证书", no="1"))
    v = validate_ledger(bad, text)
    assert v.ledger is not None and not v.balanced
    assert any("商务分" in d and "26" in d for d in v.diffs)
    # 引用对不上 → 丢弃；全丢 → 没有台账
    bad = json.loads(_ledger_items_text())
    bad["items"][0]["evidence"] = "这句话原文里没有"
    v = validate_ledger(bad, text)
    assert v.dropped == 1 and [i["key"] for i in v.ledger["items"]] == ["S01"] and not v.balanced
    bad["items"][1]["evidence"] = "也没有"
    v = validate_ledger(bad, text)
    assert v.ledger is None and v.error is not None


@pytest.mark.parametrize("bad", [None, {"items": "x"}, {"found": False, "items": []}, {"items": []}])
def test_validate_ledger_not_found(bad):
    assert validate_ledger(bad, "文本").error is not None


def test_build_ledger_retries_with_diff_then_marks_incomplete():
    text = "商务分 13 分：企业业绩每个类似项目得 2 分。技术分 70 分：技术方案 70 分，按评委打分。"
    unbalanced = json.loads(_ledger_items_text())
    unbalanced["groups"][0]["full_score"] = 30            # 13 ≠ 30
    client = FakeClient(json.dumps(unbalanced, ensure_ascii=False), _ledger_items_text())
    ledger, status = asyncio.run(build_ledger(LedgerText(text), llm=_llm(client)))
    assert status == "ok" and ledger["balanced"] is True
    assert "不一致" in client.prompts[1] and "重新输出" in client.prompts[1]
    # 重试后仍不平：incomplete，台账保留使用
    client = FakeClient(json.dumps(unbalanced, ensure_ascii=False))
    ledger, status = asyncio.run(build_ledger(LedgerText(text), llm=_llm(client)))
    assert status == "incomplete" and ledger is not None and ledger["balanced"] is False
    # 首次不是 JSON → 也重试一次
    client = FakeClient("x", _ledger_items_text())
    ledger, status = asyncio.run(build_ledger(LedgerText(text), llm=_llm(client)))
    assert status == "ok" and len(client.prompts) == 2
    # 预算耗尽：不发调用
    client = FakeClient(_ledger_items_text())
    assert asyncio.run(build_ledger(LedgerText(text), llm=_llm(client), budget=CallBudget(0))) == (None, "not_found")
    assert client.prompts == [] and asyncio.run(build_ledger(LedgerText(""), llm=_llm(client))) == (None, "not_found")


class LedgerText:
    def __init__(self, text):
        self.text, self.sources, self.tender_doc_ids = text, [{"doc": "t.pdf", "section": "评分办法"}], ["d1"]


LEDGER = {
    "stated_total": 83,
    "groups": [{"name": "商务分", "full_score": 13}, {"name": "技术分", "full_score": 70}],
    "items": [
        {"key": "S01", "no": "2", "group": "商务分", "title": "企业业绩", "full_score": 13,
         "criteria": "每个类似项目业绩得 2 分", "evidence": "企业业绩每个类似项目得 2 分"},
        {"key": "S02", "no": "1", "group": "技术分", "title": "技术方案", "full_score": 70,
         "criteria": "按评委打分", "evidence": "技术方案 70 分"},
        {"key": "S03", "no": "3", "group": "商务分", "title": "价格分", "full_score": 0,
         "criteria": "", "evidence": "满分 83 分"},
    ],
    "balanced": True,
}


def _score_pack():
    todos = [_todo(
        "D001 业绩得分检查.md", _items("业绩核对", "得分汇总输出"), status="completed",
        result={"findings": [
            {"check_item_name": "得分汇总输出", "is_compliant": True,
             "explanation": "业绩满分13分，可确认得分8分，损失5分。", "bid_content": "业绩汇总表"},
            {"check_item_name": "业绩核对", "is_compliant": False, "explanation": "业绩二名称与合同不一致。"},
        ]},
    )]
    rows = [{"key": "D001-01-01", "rule_code": "D001", "title": "业绩二名称与合同不一致",
             "group_primary": True, "score_refs": []},
            {"key": "D001-01-02", "rule_code": "D001", "title": "业绩五缺少订单",
             "group_primary": False, "score_refs": []}]
    pack = build_score_evidence(todos, [], rows)
    assert set(pack) == {"D001"}
    assert "业绩满分13分，可确认得分8分" in pack["D001"]["summary"]
    assert pack["D001"]["findings"] == ["业绩二名称与合同不一致。"]
    assert pack["D001"]["item_titles"] == ["D001-01-01 业绩二名称与合同不一致"]
    return pack, {r["key"]: r for r in rows}


def test_score_evidence_skips_failed_or_unselected_rules():
    todos = [
        _todo("D001 业绩得分检查.md", status="failed", result={"findings": [{"explanation": "满分 8 分"}]}),
        _todo("A004 投标函检查.md", status="completed", result={"findings": [{"explanation": "满分 8 分"}]}),
    ]
    assert build_score_evidence(todos, [], []) == {}
    assert build_evidence_text({}) == ""


def test_validate_score_rows_downgrades_bad_rows():
    pack, keys = _score_pack()
    parsed = {"rows": [
        # 合法：risk 区间
        {"key": "S01", "checked_by": ["d001"], "status": "risk", "estimated": 8, "low": 8, "high": 9,
         "reason": "名称不一致", "recoverable": 1, "evidence": "业绩满分13分，可确认得分8分",
         "checklist_keys": ["D001-01-01", "NOPE"]},
        # 区间颠倒（low > high）：降为 unquantified
        {"key": "S02", "checked_by": ["D001"], "status": "risk", "low": 60, "high": 50,
         "evidence": "业绩满分13分，可确认得分8分", "checklist_keys": []},
    ]}
    rows = validate_score_rows(parsed, LEDGER["items"], pack, keys)
    r1, r2, r3 = rows
    assert r1["status"] == "risk" and (r1["estimated"], r1["low"], r1["high"]) == (8, 8, 9)
    assert r1["checked_by"] == ["D001"] and r1["checklist_keys"] == ["D001-01-01"]
    assert r2["status"] == "unquantified" and r2["low"] is None and r2["high"] is None
    # 台账里没输出的行补成未评估；满分 0 → 不适用
    assert r3["status"] == "not_applicable" and r3["checked_by"] == []
    assert [r["key"] for r in rows] == ["S01", "S02", "S03"]


def test_validate_score_rows_no_evidence_or_unknown_rule():
    pack, keys = _score_pack()
    rows = validate_score_rows({"rows": [
        {"key": "S01", "checked_by": ["D003"], "status": "estimated", "estimated": 10,
         "evidence": "业绩满分13分，可确认得分8分"},                                        # D003 本次没跑 → 未评估
        {"key": "S02", "checked_by": ["D001"], "status": "estimated", "estimated": 70,
         "evidence": "证据包里没有这句话"},                                   # 引用对不上 → 无法量化…但也没有清单行 → 未评估
    ]}, LEDGER["items"], pack, keys)
    assert rows[0]["status"] == "unassessed" and rows[0]["estimated"] is None and rows[0]["checked_by"] == []
    assert rows[1]["status"] == "unassessed" and rows[1]["evidence"] == ""
    # 有清单行支撑但引用对不上 → 无法量化；estimated 超过满分 → 无法量化
    rows = validate_score_rows({"rows": [
        {"key": "S01", "checked_by": ["D001"], "status": "unquantified", "evidence": "没有的话",
         "checklist_keys": ["D001-01-01"]},
        {"key": "S02", "checked_by": ["D001"], "status": "estimated", "estimated": 99,
         "evidence": "业绩满分13分，可确认得分8分"},
    ]}, LEDGER["items"], pack, keys)
    assert rows[0]["status"] == "unquantified" and rows[0]["evidence"] == ""
    assert rows[1]["status"] == "unquantified"


def test_validate_score_rows_full_score_zero_and_recoverable_clamp():
    pack, keys = _score_pack()
    rows = validate_score_rows({"rows": [
        {"key": "S01", "checked_by": ["D001"], "status": "estimated", "estimated": 12, "low": 12, "high": 12,
         "recoverable": 9, "evidence": "业绩满分13分，可确认得分8分"},
    ]}, LEDGER["items"], pack, keys)
    assert rows[0]["recoverable"] == 1                 # 最多挽回 满分 - 最低分
    assert validate_score_rows("junk", LEDGER["items"], pack, keys)[0]["status"] == "unassessed"


def test_compute_totals_formula_and_rounding():
    rows = [
        {"status": "estimated", "full_score": 10, "low": 8, "high": 8},
        {"status": "risk", "full_score": 13, "low": 8, "high": 9},
        {"status": "unquantified", "full_score": 7, "low": None, "high": None},
        {"status": "unassessed", "full_score": 70, "low": None, "high": None},
        {"status": "not_applicable", "full_score": 0, "low": None, "high": None},
    ]
    assert compute_totals(rows) == {
        "evaluated_full": 30, "estimated_low": 16, "estimated_high": 24,     # 17 + 无法量化的 7
        "unquantified_full": 7, "unassessed_full": 70, "total_full": 100,
    }
    table = make_score_table(rows)
    assert table["mode"] == "ledger" and table["ledger_status"] == "ok" and table["totals"]["estimated_high"] == 24


def test_category_table_fallback_and_write_back():
    table = category_table([
        {"code": "D001", "name": "业绩得分检查", "full_score": 8, "estimated_score": 5, "note": "缺1项订单"},
        {"code": "D002", "name": "企业证书能力得分检查", "full_score": 10, "estimated_score": None, "note": ""},
        {"code": "D003", "name": "团队（人员）得分检查", "full_score": None, "estimated_score": None, "note": ""},
    ])
    assert table["mode"] == "category" and table["ledger_status"] == "not_found"
    assert [r["status"] for r in table["rows"]] == ["estimated", "unquantified", "unassessed"]
    assert [r["key"] for r in table["rows"]] == ["D001", "D002", "D003"]
    assert table["totals"]["evaluated_full"] == 18 and table["totals"]["estimated_low"] == 5
    assert table["totals"]["estimated_high"] == 15                     # 5 + 无法量化的 10

    rows = [{"key": "D001-01-01", "score_refs": ["OLD"]}, {"key": "D001-01-02", "score_refs": []}]
    write_back_score_refs(rows, [
        {"key": "S01", "checklist_keys": ["D001-01-02", "D001-01-01"]},
        {"key": "S02", "checklist_keys": ["NOPE"]},
        {"key": "S03", "checklist_keys": ["D001-01-01"]},
    ])
    assert [r["score_refs"] for r in rows] == [["S01", "S03"], ["S01"]]


def test_reconcile_scores_retries_once_then_gives_up():
    pack, keys = _score_pack()
    client = FakeClient("not json", json.dumps({"rows": [
        {"key": "S01", "checked_by": ["D001"], "status": "estimated", "estimated": 8,
         "evidence": "业绩满分13分，可确认得分8分", "checklist_keys": ["D001-01-01"]},
    ]}))
    rows = asyncio.run(reconcile_scores(LEDGER["items"], pack, keys, llm=_llm(client)))
    assert rows[0]["status"] == "estimated" and len(client.prompts) == 2
    client = FakeClient("nope")
    assert asyncio.run(reconcile_scores(LEDGER["items"], pack, keys, llm=_llm(client))) is None
    # 没有任何评分类大类跑成功：不调用，全部未评估
    client = FakeClient("x")
    rows = asyncio.run(reconcile_scores(LEDGER["items"], {}, {}, llm=_llm(client)))
    assert [r["status"] for r in rows] == ["unassessed", "unassessed", "not_applicable"]
    assert client.prompts == []
    assert asyncio.run(reconcile_scores([], pack, keys, llm=_llm(client))) is None


# ---------------------------------------------------------------------------
# 总体报告 v2：输入 / 组装
# ---------------------------------------------------------------------------

from backend.agent.report_agent import (  # noqa: E402
    assemble_report as assemble_v2,
    build_report_input as build_input_v2,
    build_user_prompt,
)
from backend.services.review_consolidation.common import assign_keys, check_item_row  # noqa: E402


def _rows_for(todos, findings):
    rows = []
    for pack in index_check_item_packs(findings, todos):
        for f in pack.findings:
            row = check_item_row(pack, f)
            rows.append(row)
    assign_keys(rows)
    return rows


def test_report_input_uses_action_titles_and_item_keys():
    todos = [_todo(A009, _items("否决条款响应"))]
    findings = [_finding(A009, "否决条款响应", "critical", "说明" * 300)]
    rows = _rows_for(todos, findings)
    rows[0]["title"] = "4 份承诺书未加盖公章"
    extra = dict(rows[0], key="A009-01-02", title="承诺函III未响应", group_primary=False)
    rows.append(extra)                                       # 同组次要行不进报告输入
    report_input = build_input_v2(todos, findings, action_items=rows)
    group = report_input["categories"][0]["risk_groups"][0]
    assert group["issue"] == "4 份承诺书未加盖公章"            # 取代"说明前 200 字"
    assert "_item_keys" not in group
    assert report_input["item_keys"] == {"A009#1": ["A009-01-01"]}
    assert "item_keys" not in build_user_prompt(report_input)
    # 没给清单行：沿用说明前 200 字
    legacy = build_input_v2(todos, findings)
    legacy_issue = legacy["categories"][0]["risk_groups"][0]["issue"]
    assert legacy_issue == "说明" * 100 + "…"                 # 沿用"说明前 200 字"
    assert legacy["item_keys"] == {}


def test_assemble_report_v2_adds_action_count_and_item_keys():
    todos = [_todo(A004, _items("投标函盖章", "报价")), _todo(A009, _items("否决条款响应"))]
    findings = [
        _finding(A004, "投标函盖章", "critical", "投标函未加盖法人章。"),
        _finding(A004, "报价", "major", "大小写不一致。"),
        _finding(A009, "否决条款响应", "critical", "承诺函仅响应3/5项。"),
    ]
    rows = _rows_for(todos, findings)
    report_input = build_input_v2(todos, findings, action_items=rows)
    llm_output = {"rejection_judgments": {"A004#1": True}}
    report = assemble_v2(report_input, llm_output, action_items=rows)
    # 不给清单：仍是 schema 1、旧键原样
    assert report["schema_version"] == 1 and "action_checklist" not in report and "score_table" not in report
    assert set(report) == {"schema_version", "generated_at", "degraded", "summary", "rejection_risk",
                           "risk_sections", "score_items"}
    crit = {e["rule_doc_code"]: e for e in report["risk_sections"]["critical"]}
    assert crit["A004"]["count"] == 1 and crit["A004"]["action_count"] == 1
    assert crit["A004"]["item_keys"] == ["A004-01-01"] and crit["A004"]["rejection_related"] is True
    assert crit["A009"]["item_keys"] == ["A009-01-01"]
    major = report["risk_sections"]["major"][0]
    assert major["rule_doc_code"] == "A004" and major["action_count"] == 1
    assert report["rejection_risk"]["level"] == "高"
    # 给了清单与评分表：schema 2，旧键不变
    checklist = finalize_checklist(copy.deepcopy(rows), degraded=[])
    v2 = assemble_v2(report_input, llm_output, degraded=True, action_items=rows,
                     action_checklist=checklist, score_table=category_table([]))
    assert v2["schema_version"] == 2 and v2["action_checklist"] is checklist and v2["score_table"]["mode"] == "category"
    assert v2["summary"] == report["summary"] and v2["risk_sections"] == report["risk_sections"]


# ---------------------------------------------------------------------------
# 编排：开关 / 预算 / 端到端（假会话 + 按提示词路由的脚本化客户端）
# ---------------------------------------------------------------------------

from backend.agent.report_agent import generate_overall_report
from backend.services.review_consolidation import pipeline as pipeline_mod
from backend.services.review_consolidation.pipeline import ConsolidationOptions


class _NoRateLimit:
    """单测不碰集群限流器（Redis 计数在共享的预发布实例上）."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def _no_rate_limiter(monkeypatch):
    """单测不碰集群限流器（Redis 计数在共享的预发布实例上）.

    限流器模块导入不了时（别的分支正在改它、文件处在编辑中间态），往 sys.modules 放一个
    只有 acquire_llm_rate_limit 的替身：汇总层对它是函数内延迟导入，拿到的就是替身。
    这样本文件的结果只取决于汇总层自己的代码，不随那个文件的状态摆动。
    """
    mod_name = "backend.services.llm_rate_limiter"
    try:
        import backend.services.llm_rate_limiter as limiter_mod  # noqa: F401
    except Exception:  # noqa: BLE001 — SyntaxError / ImportError 等：用替身顶上
        import types

        fake = types.ModuleType(mod_name)
        fake.acquire_llm_rate_limit = _NoRateLimit
        monkeypatch.setitem(sys.modules, mod_name, fake)
        return
    monkeypatch.setattr(limiter_mod, "acquire_llm_rate_limit", _NoRateLimit)


class _Res:
    def __init__(self, one=None, many=None):
        self.one, self.many = one, many or []

    def scalar_one_or_none(self):
        return self.one

    def scalars(self):
        return self

    def all(self):
        return list(self.many)


class _FakeSession:
    def __init__(self, results):
        self.results = list(results)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, *args, **kwargs):
        return self.results.pop(0) if self.results else _Res()


def _session_factory(scripts):
    """每次开 session 按顺序取一份查询结果脚本；用完后返回空结果."""
    calls = []

    def factory():
        index = len(calls)
        calls.append(index)
        return _FakeSession(scripts[index] if index < len(scripts) else [])

    return factory


E2E_TODOS = [
    _todo(A009, _items("集中列出否决条款的响应检查"), tid="todo-a009"),
    _todo(
        "D001 业绩得分检查.md", _items("业绩核对", "得分汇总输出"), tid="todo-d001",
        result={"findings": [{
            "check_item_name": "得分汇总输出", "is_compliant": True,
            "explanation": "业绩满分13分，可确认得分8分，损失5分。", "bid_content": "业绩汇总表",
        }]},
    ),
    _todo("E001 签字盖章检查.md", [], tid="todo-e001"),
]
E2E_FINDINGS = [
    _finding(A009, "集中列出否决条款的响应检查", "critical", LABELED_EXPL, fid="f1"),
    _finding("D001 业绩得分检查.md", "业绩核对", "major", "业绩二名称与合同不一致。", fid="f2"),
]
E2E_USER = SimpleNamespace(
    id="u1", external_user_id=7, username="tester", enterprise_name="测试企业", interior_user=False,
)


def _main_results(docs=(), bid_pages=()):
    """标准任务的查询脚本，顺序 = generate_overall_report 里的查询顺序：
    task, project, todos, findings, tender_docs, bid page_count, user."""
    return [
        _Res(one=SimpleNamespace(id="t1", project_id="p1")),
        _Res(one=SimpleNamespace(id="p1", user_id="u1")),
        _Res(many=E2E_TODOS),
        _Res(many=E2E_FINDINGS),
        _Res(many=list(docs)),
        _Res(many=list(bid_pages)),                     # 投标文档 page_count（空 = 不做越界判断）
        _Res(one=E2E_USER),
    ]


def _atomize_answer(user: str) -> str:
    if "集中列出否决条款的响应检查" in user:
        return json.dumps({"items": [
            {"check_no": 1, "covers": ["L2"], "title": "承诺书I、II未加盖公章",
             "problem": "承诺书I、承诺书II落款处未加盖公章。", "fix": "在承诺书落款处补盖公章",
             "fix_derived": False, "severity": "critical", "needs_confirmation": False, "confirm_reason": None,
             "basis": "须响应全部否决条款", "location": {"doc": "承诺书", "pages": [57], "location_text": "- 不符合项1：57"},
             "source_quote": "承诺书I、承诺书II未加盖公章"},
            {"check_no": 1, "covers": ["L3"], "title": "承诺函III未响应第5条", "problem": "承诺函III未响应第5条否决条款。",
             "fix": "补写第5条响应", "fix_derived": False, "severity": "major", "needs_confirmation": False,
             "confirm_reason": None, "basis": "", "location": {"doc": "承诺函III", "pages": [61], "location_text": "- 不符合项2：61"},
             "source_quote": "承诺函III未响应第5条否决条款"},
            {"check_no": 1, "covers": ["L4"], "title": "授权委托书原件待确认", "problem": "无法确认授权委托书是否为原件。",
             "fix": "核对原件", "fix_derived": False, "severity": None, "needs_confirmation": True,
             "confirm_reason": "需人工核对原件", "basis": "", "location": {"doc": "授权委托书", "pages": [], "location_text": "- 不符合项3：未知"},
             "source_quote": "授权委托书无法确认是否为原件"},
        ]}, ensure_ascii=False)
    return json.dumps({"items": [
        {"check_no": 1, "covers": ["L1"], "title": "业绩二名称与合同不一致", "problem": "业绩二名称与合同不一致。",
         "fix": "以合同为准更正", "fix_derived": False, "severity": "major", "needs_confirmation": False,
         "confirm_reason": None, "basis": "", "location": {"doc": "业绩汇总表", "pages": [], "location_text": ""},
         "source_quote": "业绩二名称与合同不一致"},
    ]}, ensure_ascii=False)


REPORT_ANSWER = json.dumps({
    "category_summaries": {"A009": {"critical": "承诺书未盖章"}},
    "rejection_judgments": {},
    "rejection_reason": "承诺函未响应触及否决条款",
    "score_items": [],
}, ensure_ascii=False)
RECONCILE_ANSWER = json.dumps({"rows": [
    {"key": "S01", "checked_by": ["D001"], "status": "risk", "estimated": 8, "low": 8, "high": 9,
     "reason": "业绩二名称不一致", "recoverable": 1, "evidence": "业绩满分13分，可确认得分8分",
     "checklist_keys": ["D001-01-01"]},
]}, ensure_ascii=False)

E2E_ROUTES = [
    ("拆分规则", _atomize_answer),
    ("整理规则", _ledger_items_text()),
    ("归组规则", '{"groups": [["A009-01-01", "D001-01-01"]]}'),
    ("对账规则", RECONCILE_ANSWER),
]


class RouterClient:
    """按提示词里的规则段落路由到脚本化应答；都匹配不上的是总体报告那次调用."""

    def __init__(self, routes=E2E_ROUTES, default=REPORT_ANSWER):
        self.routes, self.default, self.calls = list(routes), default, []

    async def generate(self, messages=None, **kwargs):
        user = messages[-1].content
        self.calls.append(user)
        for marker, answer in self.routes:
            if marker in user:
                return SimpleNamespace(content=answer(user) if callable(answer) else answer, usage=None)
        return SimpleNamespace(content=self.default, usage=None)

    def called(self, marker: str) -> int:
        return sum(1 for c in self.calls if marker in c)


def _set_options(monkeypatch, **overrides):
    options = ConsolidationOptions(**overrides)
    monkeypatch.setattr(pipeline_mod, "options_from_settings", lambda: options)
    return options


# 端到端用例默认验证「汇总层全开」的形态：_run 未被 _set_options 覆盖时把开关钉成全开，
# 不依赖 config 的默认值（生产默认值由 test_production_switch_defaults 单独守住：
# 2026-11-29 起 P0 + P1 原子化/归组 + P2 评分表 + 判定表全部默认开启）。
_ALL_ON = ConsolidationOptions()
_real_options_from_settings = pipeline_mod.options_from_settings


def _tender_doc(tmp_path):
    path = tmp_path / "tender.md"
    path.write_text(TENDER_MD, encoding="utf-8")
    return SimpleNamespace(id="doc1", original_filename="招标文件.pdf", parsed_markdown_path=str(path))


def _run(session_factory, client, events=None):
    pinned = pipeline_mod.options_from_settings is not _real_options_from_settings
    if not pinned:
        pipeline_mod.options_from_settings = lambda: _ALL_ON
    try:
        return asyncio.run(generate_overall_report(
            "t1", session_factory, llm_client=client,
            event_callback=(lambda t, d: events.append(t)) if events is not None else None,
            meter_usage=False,          # 单测不写用量（会落到共享的预发布库）
        ))
    finally:
        if not pinned:
            pipeline_mod.options_from_settings = _real_options_from_settings


def _enable_severity_table(monkeypatch):
    """判定表的开关不在 ConsolidationOptions 里（独立配置项），这里显式钉成开启，不依赖 config 默认值."""
    from functools import cache

    import backend.config as config_mod

    base = cache(config_mod.Settings)()
    monkeypatch.setattr(base, "review_severity_table_enabled", True, raising=False)
    monkeypatch.setattr(config_mod, "get_settings", lambda: base)
    monkeypatch.setattr(pipeline_mod.settings if hasattr(pipeline_mod, "settings") else config_mod, "get_settings", lambda: base)
    return base


def test_generate_overall_report_end_to_end_v2(monkeypatch, tmp_path):
    _enable_severity_table(monkeypatch)      # 本用例验证「全开 + 判定表生效」的形态
    client = RouterClient()
    events: list[str] = []
    report = _run(_session_factory([_main_results(docs=[_tender_doc(tmp_path)])]), client, events)

    assert report is not None and report["schema_version"] == 2
    checklist = report["action_checklist"]
    assert checklist["mode"] == "atomic" and checklist["degraded"] == []
    # 等级降序 → 涉废标 → 待确认靠后；同组次要行紧跟主行且没有 seq。
    # 严重度判定表（doc 33 的 3.3）生效后的等级：
    # - "承诺函III未响应否决条款"从模型给的 major 升为 critical（A009 反例原文就是"仅响应了 3 项，遗漏 2 项"）；
    # - "授权委托书原件待确认"属"看不清 / 待核实"类：统一为 major + 待确认（不再沿用继承来的 critical）。
    assert [(r["key"], r["seq"]) for r in checklist["items"]] == [
        ("A009-01-01", 1), ("D001-01-01", None), ("A009-01-02", 2), ("A009-01-03", 3),
    ]
    assert [r["severity"] for r in checklist["items"]] == ["critical", "major", "critical", "major"]
    assert [r["severity_source"] for r in checklist["items"]] == ["table", "llm", "table", "table"]
    assert checklist["items"][2]["severity_before_table"] == "major"        # 模型原判留档
    assert checklist["items"][3]["needs_confirmation"] is True              # 待确认类：major + 待确认
    member = checklist["items"][1]
    assert member["group_id"] == "G1" and member["group_primary"] is False and member["group_size"] == 2
    assert checklist["items"][0]["group_size"] == 2
    assert checklist["stats"] == {
        "total": 3, "critical": 2, "major": 1, "minor": 0,
        "rejection_related": 3, "needs_confirmation": 1, "grouped_duplicates": 1,
        "hints": 0, "e001_filtered": 0, "seal_conflicts": 0,
    }
    # 评分表：台账逐项对账，合计由代码算
    score = report["score_table"]
    assert score["mode"] == "ledger" and score["ledger_status"] == "ok"
    assert score["tender_source"] == [{"doc": "招标文件.pdf", "section": "第三章 评分办法"}]
    assert score["ledger"]["tender_doc_ids"] == ["doc1"] and score["ledger"]["balanced"] is True
    assert [(r["key"], r["status"], r["low"], r["high"]) for r in score["rows"]] == [
        ("S01", "risk", 8, 9), ("S02", "unassessed", None, None),
    ]
    assert score["totals"] == {
        "evaluated_full": 13, "estimated_low": 8, "estimated_high": 9,
        "unquantified_full": 0, "unassessed_full": 70, "total_full": 83,
    }
    assert member["score_refs"] == ["S01"] and checklist["items"][0]["score_refs"] == []
    # 总体报告：风险条目带清单行数与行键；原 count（检查项数）不动
    crit = report["risk_sections"]["critical"][0]
    # A009 只有一个检查项（等级取最重 = 严重）：条目里只列严重的 2 条主行；同一检查项下
    # 那条 major 行按自己的等级在 major 段另列一条（38 号 P1-2：每一行只出现在与自己等级相同的段）
    assert crit["rule_doc_code"] == "A009" and crit["count"] == 1 and crit["action_count"] == 2
    assert crit["item_keys"] == ["A009-01-01", "A009-01-02"]
    a009_major, major = report["risk_sections"]["major"]
    assert a009_major["rule_doc_code"] == "A009" and a009_major["count"] == 1 and a009_major["action_count"] == 1
    assert a009_major["item_keys"] == ["A009-01-03"]
    # D001 唯一的一行是同组次要行：不计入 action_count，原 count（检查项数）不动
    assert major["rule_doc_code"] == "D001" and major["count"] == 1 and "action_count" not in major
    assert major["item_keys"] == ["D001-01-01"]
    # 分布按"检查项×等级"计：A009 那个检查项在 critical、major 各计 1；风险项数仍按检查项计
    assert report["summary"]["severity_dist"] == {"critical": 1, "major": 2, "minor": 0}
    assert report["summary"]["risk_item_count"] == 2
    assert report["rejection_risk"]["reason"] == "承诺函未响应触及否决条款"
    # 总体报告的输入用了清单标题，没用说明前 200 字
    report_prompt = next(c for c in client.calls if "category_summaries" in c)
    assert "承诺书I、II未加盖公章" in report_prompt and "第5部分承诺书存在以下问题" not in report_prompt
    assert "item_keys" not in report_prompt
    # LLM 调用：A 2（两个大类各一次）+ C1 1 + B 1 + C2 1 + 总体报告 1
    assert (client.called("拆分规则"), client.called("整理规则"), client.called("归组规则"),
            client.called("对账规则"), len(client.calls)) == (2, 1, 1, 1, 6)
    assert events == ["report_llm_started", "progress", "progress"]


def test_switch_consolidation_off_gives_check_item_rows(monkeypatch, tmp_path):
    _set_options(monkeypatch, consolidation_enabled=False)
    client = RouterClient()
    report = _run(_session_factory([_main_results(docs=[_tender_doc(tmp_path)])]), client)

    checklist = report["action_checklist"]
    assert checklist["mode"] == "check_item"
    assert [r["key"] for r in checklist["items"]] == ["A009-01-01", "D001-01-01"]
    assert [r["origin"] for r in checklist["items"]] == ["check_item", "check_item"]
    assert client.called("拆分规则") == 0 and client.called("归组规则") == 0
    assert report["score_table"]["mode"] == "ledger"            # 评分表不受影响
    assert checklist["items"][1]["score_refs"] == ["S01"]


def test_switch_grouping_off_keeps_duplicates(monkeypatch, tmp_path):
    _set_options(monkeypatch, grouping_enabled=False)
    client = RouterClient()
    report = _run(_session_factory([_main_results(docs=[_tender_doc(tmp_path)])]), client)

    checklist = report["action_checklist"]
    assert client.called("归组规则") == 0 and client.called("拆分规则") == 2
    assert all(r["group_id"] is None and r["group_primary"] for r in checklist["items"])
    assert checklist["stats"]["total"] == 4 and checklist["stats"]["grouped_duplicates"] == 0
    assert [r["seq"] for r in checklist["items"]] == [1, 2, 3, 4]
    # 没有归组：每个大类的清单行都计入 action_count
    assert report["risk_sections"]["major"][0]["action_count"] == 1


def test_switch_score_table_off(monkeypatch, tmp_path):
    _set_options(monkeypatch, score_table_enabled=False)
    client = RouterClient()
    report = _run(_session_factory([_main_results(docs=[_tender_doc(tmp_path)])]), client)

    assert "score_table" not in report and report["schema_version"] == 2
    assert client.called("整理规则") == 0 and client.called("对账规则") == 0
    assert all(r["score_refs"] == [] for r in report["action_checklist"]["items"])
    assert len(client.calls) == 4                        # A 2 + B 1 + 总体报告 1


def test_all_switches_off(monkeypatch):
    _set_options(monkeypatch, consolidation_enabled=False, grouping_enabled=False, score_table_enabled=False)
    client = RouterClient()
    report = _run(_session_factory([_main_results()]), client)

    assert report["action_checklist"]["mode"] == "check_item" and "score_table" not in report
    assert len(client.calls) == 1 and "拆分规则" not in client.calls[0]   # 只剩总体报告那一次


def test_production_switch_defaults(monkeypatch):
    """生产默认值是产品决定，不是实现细节（2026-11-29 用户决策：P1/P2 与判定表全部开启）。

    走真实的 get_settings()，不经过 _set_options。谁要改默认值，必须同时改这里。
    此前（doc 33 §3.1）P1/P2 与判定表默认关闭、等预发布真实模型数据与业务口径确认；
    用户看过决策说明后决定上线即开。
    """
    monkeypatch.delenv("REVIEW_CONSOLIDATION_ENABLED", raising=False)
    monkeypatch.delenv("REVIEW_GROUPING_ENABLED", raising=False)
    monkeypatch.delenv("REVIEW_SCORE_TABLE_ENABLED", raising=False)
    monkeypatch.delenv("REVIEW_SEVERITY_TABLE_ENABLED", raising=False)
    monkeypatch.delenv("REVIEW_IMAGE_EVIDENCE_GATE_ENABLED", raising=False)
    monkeypatch.delenv("REVIEW_CONSOLIDATION_RATE_LIMIT_WAIT", raising=False)
    monkeypatch.delenv("REVIEW_CONSOLIDATION_RATE_WAIT_TOTAL", raising=False)
    monkeypatch.setattr(pipeline_mod, "options_from_settings", _real_options_from_settings)
    from functools import cache

    import backend.config as config_mod

    monkeypatch.setattr(config_mod, "get_settings", cache(config_mod.Settings))

    options = _real_options_from_settings()
    assert options.consolidation_enabled is True, "P1 原子化：用户决策默认开启"
    assert options.grouping_enabled is True, "P1 归组：用户决策默认开启"
    assert options.score_table_enabled is True, "P2 评分表：用户决策默认开启"
    # 等限流放行：单次 90 秒（子代理观测到的最长排队 43 秒）、单任务累计 150 秒（38 号复盘）
    assert options.rate_limit_wait == 90.0 and options.rate_wait_total == 150.0
    settings = config_mod.get_settings()
    assert settings.review_severity_table_enabled is True, "3.3 判定表：用户确认口径后默认开启"
    assert settings.review_image_evidence_gate_enabled is True, "3.2 图片取证门禁：零 LLM、确定性，默认开启"


def test_ledger_reused_for_same_tender_docs(monkeypatch, tmp_path):
    prior_ledger = {
        "tender_doc_ids": ["doc1"], "balanced": True, "stated_total": 83,
        "groups": [{"name": "商务分", "full_score": 13}],
        "items": [{"key": "S01", "no": "2", "group": "商务分", "title": "企业业绩", "full_score": 13,
                   "criteria": "每个类似项目业绩得 2 分", "evidence": "企业业绩每个类似项目得 2 分"}],
        "tender_source": [{"doc": "招标文件.pdf", "section": "上一任务的评分办法"}],
    }
    factory = _session_factory([
        _main_results(docs=[_tender_doc(tmp_path)]),
        [_Res(many=[("t0", {"score_table": {"ledger": prior_ledger}})])],
    ])
    client = RouterClient()
    report = _run(factory, client)

    score = report["score_table"]
    assert score["mode"] == "ledger" and score["ledger_status"] == "reused"
    assert score["tender_source"] == [{"doc": "招标文件.pdf", "section": "第三章 评分办法"}]
    assert [r["key"] for r in score["rows"]] == ["S01"] and score["rows"][0]["status"] == "risk"
    assert client.called("整理规则") == 0 and client.called("对账规则") == 1

    # 招标文件换过（id 集合不同）→ 不复用，重新提取
    factory = _session_factory([
        _main_results(docs=[_tender_doc(tmp_path)]),
        [_Res(many=[("t0", {"score_table": {"ledger": dict(prior_ledger, tender_doc_ids=["doc0"])}})])],
    ])
    client = RouterClient()
    report = _run(factory, client)
    assert report["score_table"]["ledger_status"] == "ok" and client.called("整理规则") == 1


class SlowClient:
    def __init__(self, delay, content="{}"):
        self.delay, self.content, self.calls = delay, content, 0

    async def generate(self, messages=None, **kwargs):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return SimpleNamespace(content=self.content, usage=None)


def test_budget_exhausted_still_returns_report(monkeypatch):
    _set_options(monkeypatch, budget_seconds=0.05, call_timeout=0.5)
    client = SlowClient(0.3)
    started = time.monotonic()
    report = _run(_session_factory([_main_results()]), client)

    assert time.monotonic() - started < 2.0
    assert report is not None and report["schema_version"] == 2
    checklist = report["action_checklist"]
    assert [r["origin"] for r in checklist["items"]] == ["rule_split"] * 3 + ["check_item"]
    assert all("阶段预算耗尽" in d for d in checklist["degraded"]) and len(checklist["degraded"]) == 2
    assert report["score_table"]["mode"] == "category"           # 台账没来得及提取 → 大类级
    # 调用：A 2（各大类 1 次，重试因预算耗尽没发出）+ B 1 + 总体报告 1；没有台账所以没有 C1 / C2
    assert client.calls == 4


class BoomClient:
    async def generate(self, messages=None, **kwargs):
        raise RuntimeError("provider down")


def test_llm_errors_degrade_gracefully(monkeypatch, tmp_path):
    _set_options(monkeypatch)
    report = _run(_session_factory([_main_results(docs=[_tender_doc(tmp_path)])]), BoomClient())

    assert report is not None and report["degraded"] is True and report["schema_version"] == 2
    checklist = report["action_checklist"]
    assert checklist["mode"] == "check_item"
    assert [r["origin"] for r in checklist["items"]] == ["rule_split"] * 3 + ["check_item"]
    assert checklist["degraded"] == [
        "A009 明确否决条款检查：拆分调用失败、超时或输出非法，已按条目切分",
        "D001 业绩得分检查：拆分调用失败、超时或输出非法，已按条目切分",
    ]
    score = report["score_table"]
    assert score["mode"] == "category" and score["ledger_status"] == "not_found"
    assert score["rows"] == []                                   # 总体报告也失败 → 没有 3 行大类级
    # 报告本身仍按规则评级（A009 规则直接涉废标 → 高）
    assert report["rejection_risk"]["level"] == "高"


def test_task_not_found_returns_none():
    assert asyncio.run(generate_overall_report(
        "missing", _session_factory([[_Res(one=None)]]), llm_client=RouterClient(), meter_usage=False,
    )) is None


def test_pdf_checklist_folds_group_members():
    from backend.services.pdf_export import build_review_pdf

    rows = [_gkey("A004-01-01", "A004", "critical", title="投标函未加盖法人章"),
            _gkey("A001-01-01", "A001", "critical", title="投标函签章不全"),
            _gkey("A009-01-01", "A009", "critical", title="承诺函未响应")]
    apply_groups(rows, [["A004-01-01", "A001-01-01"]])
    checklist = finalize_checklist(rows, degraded=[])
    pdf_bytes = build_review_pdf(
        "归组项目", None,
        {"category_count": 3, "check_item_count": 3, "risk_item_count": 3},
        _pdf_groups(), overall_report=_overall_v1(), checklist=checklist["items"],
    )
    assert pdf_bytes[:5] == b"%PDF-"
    body = "".join(_pdf_text(pdf_bytes).split())
    assert "另1条同类" in body and "A001" in body
    assert body.count("投标函签章不全") <= 1                      # 次要行不单独出，只在附录明细里


# ---------------------------------------------------------------------------
# PDF：修改清单章 / 预估评分表章 / 旧版式回归
# ---------------------------------------------------------------------------

def _pdf_groups():
    return [{
        "label": "A004 投标函检查",
        "is_compliant": False,
        "non_compliant_count": 1,
        "findings": [{
            "check_item_name": "投标函盖章",
            "requirement_key": "req_1",
            "requirement_content": "投标函须加盖法人章",
            "bid_content": "未盖章",
            "is_compliant": False,
            "severity": "critical",
            "location_page": 3,
            "location_line": None,
            "suggestion": "补盖公章",
            "explanation": "投标函未加盖法人章",
        }],
    }]


def _overall_v1():
    return {
        "schema_version": 1,
        "generated_at": "2026-11-24T00:00:00+00:00",
        "degraded": False,
        "summary": {
            "category_count": 3, "check_item_count": 3, "risk_item_count": 3,
            "severity_dist": {"critical": 1, "major": 0, "minor": 0},
            "failed_categories": [],
        },
        "rejection_risk": {"level": "中", "reason": "投标函未盖章"},
        "risk_sections": {
            "critical": [{"rule_doc": "A004 投标函检查", "rule_doc_code": "A004",
                          "count": 1, "summary": "投标函未按要求加盖法人章",
                          "rejection_related": True}],
            "major": [], "minor": [],
        },
        "score_items": [
            {"code": "D001", "name": "业绩得分检查", "full_score": 8.0,
             "estimated_score": 5.0, "note": "缺1项订单"},
        ],
    }


def _outline_titles(items) -> list[str]:
    titles: list[str] = []
    for it in items:
        if isinstance(it, list):
            titles.extend(_outline_titles(it))
        else:
            titles.append(it.title)
    return titles


def _pdf_text(pdf_bytes: bytes) -> str:
    from pypdf import PdfReader

    return "".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(pdf_bytes)).pages)


def test_pdf_checklist_chapter_pages_150_rows():
    """清单 150 行必须分页成功（LongTable + repeatRows），章名与书签同步."""
    from pypdf import PdfReader

    from backend.services.pdf_export import build_review_pdf

    todos = [_todo(A004, _items("投标函盖章"))]
    findings = [
        _finding(A004, "投标函盖章", "major" if i % 2 else "critical",
                 f"第{i}项问题说明。" + "细节描述文字" * 40, page=i + 1, fid=f"f{i}")
        for i in range(150)
    ]
    checklist = build_check_item_rows(findings, todos)["items"]
    pdf_bytes = build_review_pdf(
        "清单项目", None,
        {"category_count": 1, "check_item_count": 1, "risk_item_count": 1},
        _pdf_groups(), overall_report=_overall_v1(), checklist=checklist,
    )
    assert pdf_bytes[:5] == b"%PDF-"
    reader = PdfReader(io.BytesIO(pdf_bytes))
    assert len(reader.pages) >= 5                           # 确实跨页
    titles = _outline_titles(reader.outline)
    assert "四、修改清单" in titles
    assert "五、评分项得分摘要" in titles                    # 原评分章顺延
    assert "附录：各大类检查明细" in titles
    body = "".join(_pdf_text(pdf_bytes).split())
    assert "修改清单" in body and "第149项问题说明" in body
    assert "第151页" not in body


def test_pdf_checklist_cell_text_is_bounded_and_markup_safe():
    """单元格含交叉 md 标记 / 超长文本时不能让导出失败；标题与说明重复时只出一遍."""
    from backend.services.pdf_export import build_review_pdf

    todos = [_todo(A004, _items("投标函盖章"))]
    findings = [
        _finding(A004, "投标函盖章", "critical",
                 "`响应函：____（¥____）的首轮报价** A ` B` C", page=1, fid="f1"),
        _finding(A004, "投标函盖章", "major",
                 "问题" * 3000 + "<script>alert(1)</script>", suggestion="**补盖**公章", fid="f2"),
    ]
    checklist = build_check_item_rows(findings, todos)["items"]
    pdf_bytes = build_review_pdf(
        "标记项目", None,
        {"category_count": 1, "check_item_count": 1, "risk_item_count": 1},
        _pdf_groups(), checklist=checklist,
    )
    assert pdf_bytes[:5] == b"%PDF-"
    body = _pdf_text(pdf_bytes)
    assert "<script>" not in body
    assert "**" not in body


def test_pdf_v1_layout_keeps_legacy_score_chapter_numbering():
    """没有清单行时不出现清单章，评分摘要仍是'四、'（旧任务无库外数据）."""
    from pypdf import PdfReader

    from backend.services.pdf_export import build_review_pdf

    pdf_bytes = build_review_pdf(
        "测试项目", None,
        {"category_count": 3, "check_item_count": 3, "risk_item_count": 3},
        _pdf_groups(), overall_report=_overall_v1(),
    )
    titles = _outline_titles(PdfReader(io.BytesIO(pdf_bytes)).outline)
    assert "四、评分项得分摘要" in titles
    assert not any("修改清单" in t for t in titles)


def _score_table(**over):
    table = {
        "mode": "ledger",
        "ledger_status": "ok",
        "stated_total": 100,
        "tender_source": [{"doc": "招标文件.pdf", "section": "第三章 评标办法"}],
        "groups": [{"name": "商务分", "full_score": 30}, {"name": "技术分", "full_score": 70}],
        "ledger": {"tender_doc_ids": ["d1"], "groups": [], "items": [], "balanced": True},
        "rows": [
            {"key": "S01", "group": "商务分", "no": "1", "title": "企业证书", "full_score": 10,
             "criteria": "", "status": "estimated", "estimated": 10, "low": 10, "high": 10,
             "recoverable": 0, "reason": "证书齐全", "checked_by": ["D002"],
             "evidence": "证书齐全", "checklist_keys": []},
            {"key": "S02", "group": "商务分", "no": "2", "title": "企业业绩", "full_score": 13,
             "criteria": "", "status": "risk", "estimated": 8, "low": 8, "high": 9,
             "recoverable": 1, "reason": "业绩二名称与合同不一致", "checked_by": ["D001"],
             "evidence": "业绩满分13分，可确认得分8分", "checklist_keys": ["D001-02-01"]},
            {"key": "S03", "group": "商务分", "no": "3", "title": "履约评价", "full_score": 7,
             "criteria": "", "status": "unquantified", "estimated": None, "low": None,
             "high": None, "recoverable": None, "reason": "有不符合但分值拆不下去",
             "checked_by": ["D001"], "evidence": "评价缺一份", "checklist_keys": []},
            {"key": "S04", "group": "技术分", "no": "1", "title": "技术方案", "full_score": 70,
             "criteria": "", "status": "unassessed", "estimated": None, "low": None,
             "high": None, "recoverable": None, "reason": "", "checked_by": [],
             "evidence": "", "checklist_keys": []},
        ],
        "totals": {"evaluated_full": 30, "estimated_low": 18, "estimated_high": 32,
                   "unquantified_full": 7, "unassessed_full": 70, "total_full": 100},
    }
    table.update(over)
    return table


def test_pdf_score_table_chapter_replaces_legacy_summary():
    from pypdf import PdfReader

    from backend.services.pdf_export import build_review_pdf

    todos = [_todo("D001 业绩得分检查.md", _items("业绩核对"))]
    findings = [_finding("D001 业绩得分检查.md", "业绩核对", "major", "业绩二名称不一致。")]
    pdf_bytes = build_review_pdf(
        "评分项目", None,
        {"category_count": 1, "check_item_count": 1, "risk_item_count": 1},
        _pdf_groups(), overall_report=_overall_v1(),
        checklist=build_check_item_rows(findings, todos)["items"],
        score_table=_score_table(),
    )
    assert pdf_bytes[:5] == b"%PDF-"
    titles = _outline_titles(PdfReader(io.BytesIO(pdf_bytes)).outline)
    assert "四、修改清单" in titles and "五、预估评分表" in titles
    assert "五、评分项得分摘要" not in titles            # 被预估评分表取代
    body = _pdf_text(pdf_bytes)
    assert "企业业绩" in body and "8–9" in body
    assert "商务分 小计" in body and "技术分 小计" in body and "合计" in body
    assert "18–32" in body


def test_pdf_score_table_incomplete_hint_and_long_reason():
    from backend.services.pdf_export import build_review_pdf

    table = _score_table(ledger_status="incomplete", ledger={"balanced": False})
    table["rows"][1]["reason"] = "依据很长" * 200
    pdf_bytes = build_review_pdf(
        "评分项目", None,
        {"category_count": 1, "check_item_count": 1, "risk_item_count": 1},
        _pdf_groups(), overall_report=_overall_v1(), score_table=table,
    )
    assert pdf_bytes[:5] == b"%PDF-"
    assert "评分办法提取可能不完整" in _pdf_text(pdf_bytes)


# ---------------------------------------------------------------------------
# 废标风险等级由代码按清单判定（doc 33 的 3.4）：端到端 + 兜底报告自洽
# ---------------------------------------------------------------------------

def _risk_answer(reason="触及否决条款"):
    return json.dumps({
        "category_summaries": {}, "rejection_judgments": {}, "rejection_reason": reason, "score_items": [],
    }, ensure_ascii=False)


def test_e2e_rejection_level_is_decided_by_code_and_prompt_carries_it(monkeypatch):
    _set_options(monkeypatch)
    client = RouterClient(default=_risk_answer("承诺函未响应触及否决条款"))
    report = _run(_session_factory([_main_results()]), client)

    risk = report["rejection_risk"]
    # 清单：A009 两个坐实的严重行 + 一个待确认行 → 高；等级来源是代码
    assert risk["level"] == "高" and risk["level_source"] == "code" and risk["level_basis"] == "atomic"
    assert risk["reason"] == "承诺函未响应触及否决条款"          # 模型写的理由保留
    # 提示词里规则 3 已换成"等级已由系统判定为高"
    report_prompt = next(c for c in client.calls if "category_summaries" in c)
    assert "判定为「高」" in report_prompt and "不需要你评定级" in report_prompt
    assert "3. rejection_reason：针对全部严重风险与废标判定的总体结论" not in report_prompt


def test_e2e_level_drops_when_rejection_items_are_all_pending(monkeypatch):
    """涉废标的严重行全部待确认 → 中（改前：只要有涉废标严重项就判高）."""
    _set_options(monkeypatch)
    todos = [_todo(A009, _items("集中列出否决条款的响应检查"))]
    findings = [_finding(
        A009, "集中列出否决条款的响应检查", "critical",
        "授权委托书无法确认是否为原件。", fid="f1",
    )]
    def _factory():
        return _FakeSession([
            _Res(one=SimpleNamespace(id="t1", project_id="p1")),
            _Res(one=SimpleNamespace(id="p1", user_id="u1")),
            _Res(many=todos), _Res(many=findings), _Res(many=[]), _Res(one=E2E_USER),
        ])
    client = RouterClient(default=_risk_answer("整体风险待确认"))
    report = _run(_factory, client)
    risk = report["rejection_risk"]
    assert risk["level"] == "中" and risk["level_source"] == "code"
    assert "待人工确认" in risk["reason"] or risk["reason"] == "整体风险待确认"
    assert "判定为「中」" in next(c for c in client.calls if "category_summaries" in c)


def test_e2e_no_rejection_rows_is_low_even_with_critical(monkeypatch):
    """critical 但不涉废标（A004）→ 低；改前判中."""
    _set_options(monkeypatch, consolidation_enabled=False)
    todos = [_todo(A004, _items("投标函盖章"))]
    findings = [_finding(A004, "投标函盖章", "critical", "投标函未加盖法人章。", fid="f1")]

    def _factory():
        return _FakeSession([
            _Res(one=SimpleNamespace(id="t1", project_id="p1")),
            _Res(one=SimpleNamespace(id="p1", user_id="u1")),
            _Res(many=todos), _Res(many=findings), _Res(many=[]), _Res(one=E2E_USER),
        ])
    client = RouterClient(default=_risk_answer("投标函盖章不规范"))
    report = _run(_factory, client)
    assert report["rejection_risk"]["level"] == "低"
    assert report["rejection_risk"]["level_source"] == "code"
    assert report["rejection_risk"]["level_basis"] == "check_item"   # 关 consolidation：检查项粒度


def test_e2e_level_recomputed_after_rejection_backfill(monkeypatch):
    """规则直接涉废标之外的大类被总体报告判为涉废标：回填后等级重算，理由改由代码给出."""
    _set_options(monkeypatch, consolidation_enabled=False)
    todos = [_todo(A004, _items("投标函盖章")), _todo("E001 签字盖章检查.md", [], tid="todo-e001")]
    findings = [_finding(A004, "投标函盖章", "critical", "投标函未加盖法人章。", fid="f1")]

    def _factory():
        return _FakeSession([
            _Res(one=SimpleNamespace(id="t1", project_id="p1")),
            _Res(one=SimpleNamespace(id="p1", user_id="u1")),
            _Res(many=todos), _Res(many=findings), _Res(many=[]), _Res(one=E2E_USER),
        ])
    default = json.dumps({
        "category_summaries": {}, "rejection_judgments": {"A004#1": True},
        "rejection_reason": "没有触及否决条款", "score_items": [],
    }, ensure_ascii=False)
    client = RouterClient(default=default)
    report = _run(_factory, client)
    risk = report["rejection_risk"]
    # 调 LLM 前预判为低（A004 不在规则直接涉废标之列）→ 提示词写的是低
    assert "判定为「低」" in next(c for c in client.calls if "category_summaries" in c)
    # 回填后 A004 那行变成涉废标且已坐实 → 高；模型那句"没有触及否决条款"是对着低写的，换成代码的说明
    assert risk["level"] == "高" and risk["level_source"] == "code"
    assert risk["reason"] != "没有触及否决条款" and "已坐实" in risk["reason"]


def test_e2e_switch_off_still_has_rejection_and_confirmation_flags(monkeypatch):
    """关 consolidation：清单行是 P0 粒度，仍带两个标记 → 等级照常由代码判定，不退回旧规则."""
    _set_options(monkeypatch, consolidation_enabled=False, grouping_enabled=False)
    client = RouterClient(default=_risk_answer("承诺函未响应"))
    report = _run(_session_factory([_main_results()]), client)
    checklist = report["action_checklist"]
    assert checklist["mode"] == "check_item"
    a009 = next(r for r in checklist["items"] if r["rule_code"] == "A009")
    assert isinstance(a009["rejection_related"], bool) and isinstance(a009["needs_confirmation"], bool)
    # P0 粒度：整个检查项的说明里有一句"无法确认"，这一行就是待确认 → 中（偏保守，见 level_basis）
    risk = report["rejection_risk"]
    assert risk["level"] == "中" and risk["level_source"] == "code" and risk["level_basis"] == "check_item"


def test_fallback_report_is_self_consistent_when_finish_crashes(monkeypatch, tmp_path):
    """finish 抛异常：清单退回 P0，风险条目指向的正是这份清单的行，评分表为大类级."""
    _set_options(monkeypatch)
    orig_finish = pipeline_mod.finish

    def _boom(ctx, report):
        raise RuntimeError("finish exploded")

    monkeypatch.setattr(pipeline_mod, "finish", _boom)
    client = RouterClient(default=_risk_answer("承诺函未响应触及否决条款"))
    report = _run(_session_factory([_main_results(docs=[_tender_doc(tmp_path)])]), client)
    monkeypatch.setattr(pipeline_mod, "finish", orig_finish)

    assert report["schema_version"] == 2
    checklist = report["action_checklist"]
    assert checklist["mode"] == "check_item"
    keys = {r["key"] for r in checklist["items"]}
    # 风险条目的 item_keys 全部能在清单里找到，action_count 与清单主行数一致
    item_keys = [k for sec in report["risk_sections"].values() for e in sec for k in e.get("item_keys", [])]
    assert item_keys and all(k in keys for k in item_keys)
    crit = report["risk_sections"]["critical"][0]
    assert crit["action_count"] == sum(1 for r in checklist["items"] if r["rule_code"] == crit["rule_doc_code"])
    # 评分表：大类级兜底（mode=category 前端与 PDF 都认），不是凭空多出来的 ledger
    score = report["score_table"]
    assert score["mode"] == "category" and set(score) >= {"rows", "totals", "ledger_status"}
    # 评级仍按这份 P0 清单由代码判定
    assert report["rejection_risk"]["level_source"] == "code"


def test_fallback_report_survives_checklist_failure(monkeypatch):
    """连 P0 清单都建不出来：仍交出一份带旧键的报告，不向上抛."""
    import backend.agent.report_agent as ra

    _set_options(monkeypatch)
    monkeypatch.setattr(pipeline_mod, "finish", lambda ctx, report: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr(ra, "build_check_item_rows", lambda findings, todos: (_ for _ in ()).throw(RuntimeError("y")))
    client = RouterClient(default=_risk_answer("承诺函未响应"))
    report = _run(_session_factory([_main_results()]), client)

    assert report is not None and report["schema_version"] == 2
    assert "action_checklist" not in report and "score_table" in report
    assert {"level", "reason", "level_source"} <= set(report["rejection_risk"])


# ---------------------------------------------------------------------------
# 越界页码置空（doc 33 的 3.5）：多分册 PDF 的"自造累计页码"
# ---------------------------------------------------------------------------

from backend.services.review_consolidation.common import (  # noqa: E402
    PAGE_LIMIT_MIN_DOC_PAGES,
    clamp_out_of_range_pages,
    page_limit_from_counts,
)


def _loc_row(key, pages, location_text="", origin="rule_split"):
    row = _gkey(key, "A009", "critical", title="问题")
    row["origin"] = origin
    row["location"] = {"doc": "投标函", "pages": list(pages), "location_text": location_text}
    return row


@pytest.mark.parametrize(
    "page_counts, expected",
    [
        ([409], 409),                      # dd65efde：409 页文档页码写到 1058
        ([720], 720),                      # 1086733f：720 页文档
        ([120, 409, 35], 409),             # 多分册：取最大（分报告的页码不标属于哪份）
        ([None], None),                    # docx：没有 page_count → 不做越界判断
        ([], None),                        # 查不到文档 → 不做越界判断
        ([1], None),                       # 图片 / Markdown 素材的占位 page_count=1 → 不参与
        ([1, 1, None], None),              # 主标书是 docx + 几张图片素材 → 仍然不做判断
        ([True], None),                    # True 不是页数
        (["409"], None),                   # 字符串不认（库里是 Integer 列，防御）
    ],
)
def test_page_limit_from_counts(page_counts, expected):
    assert page_limit_from_counts(page_counts) == expected
    assert page_limit_from_counts(None) is None


def test_out_of_range_pages_are_cleared_and_original_text_kept():
    # 409 页文档，报告写 1058（多分册累计页码）
    rows = [_loc_row("A009-01-01", [1058], "- 不符合项1：1058")]
    assert clamp_out_of_range_pages(rows, 409) == 1
    assert rows[0]["location"]["pages"] == []
    assert rows[0]["location"]["location_text"] == "- 不符合项1：1058"   # 原文保留
    assert rows[0]["location"]["out_of_range"] == [1058]
    # 720 页文档同理
    rows = [_loc_row("A009-01-01", [900])]
    clamp_out_of_range_pages(rows, 720)
    assert rows[0]["location"]["pages"] == [] and rows[0]["location"]["out_of_range"] == [900]


def test_in_range_pages_untouched_even_at_the_boundary():
    rows = [_loc_row("a", [1, 409]), _loc_row("b", [200, 201], "第 200-201 页"), _loc_row("c", [])]
    assert clamp_out_of_range_pages(rows, 409) == 0
    assert [r["location"]["pages"] for r in rows] == [[1, 409], [200, 201], []]
    assert all("out_of_range" not in r["location"] for r in rows)       # 没越界就不留标记
    assert rows[1]["location"]["location_text"] == "第 200-201 页"       # 不改原文


def test_mixed_pages_only_drop_the_ones_over_the_limit():
    rows = [_loc_row("a", [12, 1058, 30])]
    assert clamp_out_of_range_pages(rows, 409) == 1
    assert rows[0]["location"]["pages"] == [12, 30]                     # 行内合法页码保留
    assert rows[0]["location"]["out_of_range"] == [1058]
    assert rows[0]["location"]["location_text"] == "第 1058 页"          # 库字段来的行：补上原始写法


def test_no_page_limit_means_no_check():
    rows = [_loc_row("a", [1058], "第 1058 页"), _loc_row("b", [1058])]
    assert clamp_out_of_range_pages(rows, None) == 0
    assert clamp_out_of_range_pages(rows, 0) == 0
    assert [r["location"]["pages"] for r in rows] == [[1058], [1058]]
    assert all("out_of_range" not in r["location"] for r in rows)


def test_clamp_ignores_malformed_rows_and_non_int_pages():
    rows = [
        {"location": None}, {"location": "x"}, {},                                 # 结构不对：跳过
        _loc_row("a", ["1058", 12.5, True, None, 2000]),                            # 非整数页码不动，只清越界整数
        {"location": {"pages": None}}, {"location": {}},                            # 没有 pages 键
    ]
    assert clamp_out_of_range_pages(rows, 409) == 1
    assert rows[3]["location"]["pages"] == ["1058", 12.5, True, None]
    assert rows[3]["location"]["out_of_range"] == [2000]


def test_finalize_checklist_clamps_pages_and_notes_degraded():
    rows = [_loc_row("A009-01-01", [1058], "- 不符合项1：1058"), _loc_row("A009-01-02", [12], "- 不符合项2：12")]
    checklist = finalize_checklist(copy.deepcopy(rows), degraded=[], page_limit=409)
    by_text = {r["location"]["location_text"]: r for r in checklist["items"]}
    assert by_text["- 不符合项1：1058"]["location"]["pages"] == []                # 越界 → 空
    assert by_text["- 不符合项1：1058"]["location"]["out_of_range"] == [1058]
    assert by_text["- 不符合项2：12"]["location"]["pages"] == [12]                # 正常 → 不动
    assert checklist["degraded"] == ["1 处页码超出文档页数，已置空（原文见位置栏）"]
    # 没给上限：不清洗、不加降级说明（既有调用方的行为不变）
    checklist = finalize_checklist(copy.deepcopy(rows), degraded=["既有说明"])
    assert sorted(p for r in checklist["items"] for p in r["location"]["pages"]) == [12, 1058]
    assert all("out_of_range" not in r["location"] for r in checklist["items"])
    assert checklist["degraded"] == ["既有说明"]


def test_p0_rows_respect_page_limit():
    todos = [_todo(A004, _items("投标函盖章", "报价"))]
    findings = [
        _finding(A004, "投标函盖章", "critical", "投标函未加盖法人章。", page=1058, fid="f1"),
        _finding(A004, "报价", "major", "大小写不一致。", page=12, fid="f2"),
    ]
    by_item = {r["check_item"]: r for r in build_check_item_rows(findings, todos, page_limit=409)["items"]}
    assert by_item["投标函盖章"]["location"] == {
        "doc": "", "pages": [], "location_text": "第 1058 页", "out_of_range": [1058],
    }
    assert by_item["报价"]["location"]["pages"] == [12]
    # 不给上限：老行为
    rows = build_check_item_rows(findings, todos)["items"]
    assert sorted(p for r in rows for p in r["location"]["pages"]) == [12, 1058]


def _a004_results(bid_pages):
    """只有一个 A004 大类（两条明细）的任务查询脚本.

    顺序 = generate_overall_report 里的查询顺序：task, project, todos, findings, tender_docs,
    bid page_count, user。bid page_count 在 user 之前。
    """
    todos = [_todo(A004, _items("投标函盖章", "报价")), _todo("E001 签字盖章检查.md", [], tid="todo-e001")]
    findings = [
        _finding(A004, "投标函盖章", "critical", "投标函未加盖法人章。", page=1058, fid="f1"),
        _finding(A004, "报价", "major", "大小写不一致。", page=12, fid="f2"),
    ]
    return [
        _Res(one=SimpleNamespace(id="t1", project_id="p1")),
        _Res(one=SimpleNamespace(id="p1", user_id="u1")),
        _Res(many=todos), _Res(many=findings), _Res(many=[]),
        _Res(many=list(bid_pages)),                               # bid page_count
        _Res(one=E2E_USER),
    ]


def test_e2e_out_of_range_pages_cleared_through_atomize(monkeypatch):
    """端到端：P0 清单行的越界页码被置空，正常页码不受影响；docx（无 page_count）不做判断."""
    _set_options(monkeypatch, consolidation_enabled=False)
    client = RouterClient(default='{"category_summaries":{}}')

    report = _run(_session_factory([_a004_results([409])]), client)
    by_key = {r["key"]: r for r in report["action_checklist"]["items"]}
    assert by_key["A004-01-01"]["location"]["pages"] == []                  # 投标函盖章：1058 > 409 → 空
    assert by_key["A004-01-01"]["location"]["out_of_range"] == [1058]
    assert by_key["A004-02-01"]["location"]["pages"] == [12]                # 报价：正常页码不受影响
    assert all("out_of_range" not in r["location"] for k, r in by_key.items() if k != "A004-01-01")
    assert any("页码超出文档页数" in d for d in report["action_checklist"]["degraded"])

    # docx 投标文件（page_count 为空）：不做越界判断
    report = _run(_session_factory([_a004_results([None])]), client)
    by_key = {r["key"]: r for r in report["action_checklist"]["items"]}
    assert by_key["A004-01-01"]["location"]["pages"] == [1058]
    assert all("页码超出" not in d for d in report["action_checklist"]["degraded"])


def test_e2e_atomized_rows_respect_page_limit(monkeypatch):
    """原子化行与规则切分行（页码来自分报告 md 的页码段）同样受上限约束."""
    _set_options(monkeypatch)
    md = (
        "## 检查项1: 投标函盖章\n\n### 招标书要求\n须盖章。\n\n"
        "### 不符合项说明\n- 不符合项1：投标函未加盖法人章\n- 不符合项2：法人章缺失\n\n"
        "### 严重程度\ncritical\n\n"
        "### 页码\n- 不符合项1：1058\n- 不符合项2：12\n\n"
        "### 整改建议\n- 不符合项1：补盖公章\n- 不符合项2：补盖法人章\n"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
        fh.write(md)
        path = fh.name
    todos = [_todo(A004, _items("投标函盖章"), result={"report_path": path}), _todo("E001 签字盖章检查.md", [], tid="todo-e001")]
    findings = [_finding(A004, "投标函盖章", "critical", "库里的说明", fid="f1")]
    results = [
        _Res(one=SimpleNamespace(id="t1", project_id="p1")),
        _Res(one=SimpleNamespace(id="p1", user_id="u1")),
        _Res(many=todos), _Res(many=findings), _Res(many=[]),
        _Res(many=[409]),                                         # bid page_count（在 user 之前）
        _Res(one=E2E_USER),
    ]
    try:
        client = RouterClient(default='{"category_summaries":{}}')
        report = _run(_session_factory([results]), client)
    finally:
        os.unlink(path)
    (over, ok) = sorted(report["action_checklist"]["items"], key=lambda r: r["location"]["location_text"])
    assert over["location"]["pages"] == [] and over["location"]["out_of_range"] == [1058]
    assert over["location"]["location_text"] == "- 不符合项1：1058"
    assert ok["location"]["pages"] == [12]


def test_e2e_page_count_lookup_failure_does_not_block_report(monkeypatch):
    """bid page_count 查询出错：只是少一道校验，报告照常生成."""
    _set_options(monkeypatch, consolidation_enabled=False)

    class _BoomOnPageCount(_FakeSession):
        def __init__(self):
            super().__init__(_a004_results([409]))
            self.calls = 0

        async def execute(self, *a, **k):
            self.calls += 1
            if self.calls == 6:                             # 第 6 次 = bid page_count
                self.results.pop(0)
                raise RuntimeError("db hiccup")
            return await super().execute(*a, **k)

    report = _run(_BoomOnPageCount, RouterClient(default='{"category_summaries":{}}'))
    assert report is not None and report["schema_version"] == 2
    by_key = {r["key"]: r for r in report["action_checklist"]["items"]}
    assert by_key["A004-01-01"]["location"]["pages"] == [1058]      # 查不到上限：不清洗
    assert all("页码超出" not in d for d in report["action_checklist"]["degraded"])


# ---------------------------------------------------------------------------
# 38 号复盘（2026-12-03 生产 7 个任务）：拆分行按行内标签定级；表外 critical 保留并待确认；
# 严重段跟清单最终等级走；印章冲突经编排层落到清单行上（端到端：假会话 + 脚本化客户端）
# ---------------------------------------------------------------------------

from backend.services.review_consolidation.atomize import _materialize  # noqa: E402
from backend.services.review_consolidation.common import continued_sentence, row_inline_severity  # noqa: E402

RETRO38_ITEMS = ("分散否决条款的响应检查", "否决条款检查结果汇总输出")
RETRO38_EXPL = (
    "投标文件存在以下问题：\n"
    "- 不符合项1：投标文件全文未见投标人公章\n"
    "- 不符合项2：业绩证明材料主体名称与投标人名称不一致（轻微）\n"
    "- 不符合项3：投标函落款处未加盖公章"
)
RETRO38_SUMMARY_EXPL = "汇总：\n- 废标风险项1项：不含税投标总报价超过不含税最高限价"
RETRO38_BIDDER = "仁泰物业管理有限公司"                # 虚构单位
RETRO38_UNSEEN = "投标文件全文未见投标人公章"
RETRO38_LOW = "业绩证明材料主体名称与投标人名称不一致（轻微）"
RETRO38_SEAL = "投标函落款处未加盖公章"
RETRO38_OVER = "不含税投标总报价超过不含税最高限价"


def _retro38_todos():
    return [
        _todo(A009, _items(*RETRO38_ITEMS), tid="todo-a009"),
        _todo("E001 签字盖章检查.md", [], tid="todo-e001"),
    ]


def _retro38_findings():
    return [
        _finding(A009, RETRO38_ITEMS[0], "critical", RETRO38_EXPL, fid="f1"),
        _finding(A009, RETRO38_ITEMS[1], "critical", RETRO38_SUMMARY_EXPL, fid="f2"),
    ]


def _retro38_item(title, severity, check_no, covers):
    return {"check_no": check_no, "covers": covers, "title": title, "problem": f"{title}。", "fix": "", "fix_derived": False,
            "severity": severity, "needs_confirmation": False, "confirm_reason": None, "basis": "",
            "location": {"doc": "", "pages": [], "location_text": ""}, "source_quote": title}


def _retro38_atomize_answer(user: str) -> str:
    """同一大类的两个检查项在同一次拆分调用里：按 check_no 分别给行."""
    items = []
    if RETRO38_ITEMS[0] in user:
        items += [
            _retro38_item(RETRO38_UNSEEN, "critical", 1, ["L2"]),
            _retro38_item(RETRO38_LOW, "critical", 1, ["L3"]),
            _retro38_item(RETRO38_SEAL, "critical", 1, ["L4"]),
        ]
    if RETRO38_ITEMS[1] in user:
        items.append(_retro38_item(RETRO38_OVER, "critical", 2, ["L2"]))
    return json.dumps({"items": items}, ensure_ascii=False)


def _retro38_results(steps=()):
    """查询顺序 = generate_overall_report：task, project, todos, findings, tender_docs, bid page_count,
    图片预识别（document_id, image_name, status, label, ocr_text）, 投标文档 coverage_summary, user, agent_steps."""
    return [
        _Res(one=SimpleNamespace(id="t1", project_id="p1")),
        _Res(one=SimpleNamespace(id="p1", user_id="u1")),
        _Res(many=_retro38_todos()), _Res(many=_retro38_findings()), _Res(many=[]), _Res(many=[]),
        _Res(many=[("d1", "image_10.png", "ok", "营业执照", "")]),
        _Res(many=[]),
        _Res(one=E2E_USER),
        _Res(many=list(steps)),
    ]


def _retro38_seal_step():
    """E001 在商务文件第 3 页的图片上检出投标人公章（agent_steps 的一行）."""
    content = f"【印章检测】共检出 1 个印章：\n1. 红色圆形印章，置信度0.980：章面文字「{RETRO38_BIDDER}」"
    return SimpleNamespace(
        todo_id="todo-e001", step_number=1, step_type="tool_call",
        tool_args={"tool_calls": [{
            "name": "understand_image",
            "arguments": {
                "image_path": "/ws/投标-101-商务文件_20261203174237_images/page_3_img_1.jpeg",
                "prompt": "识别投标函落款处的印章",
            },
        }]},
        tool_result={"tool_results": [{"name": "understand_image", "result": {"status": "success", "content": content}}]},
    )


def test_rule_split_rows_take_the_inline_label_instead_of_inheriting():
    """报告逐条写了等级标签、没有单独的严重程度块：行按标签定级，不再继承检查项的 critical."""
    expl = ("投标文件存在以下问题：\n"
            "- 不符合项3-1（重要）：业绩证明材料的主体名称与投标人名称不一致\n"
            "- 不符合项3-2（轻微）：投标保证金章节仅以表格填写“已缴纳”\n"
            "- 不符合项3-3（minor）：投标函声明引用的条款号有误\n"
            "- 不符合项3-4：授权委托书未填写日期")
    source = _sources(_pack(A009, "分散否决条款的响应检查", expl, sev="critical"))[0]
    rows, inline = _materialize(source, rule_split_rows(source))
    assert inline == 3
    assert [(r["severity"], r["severity_inherited"]) for r in rows] == [
        ("major", False), ("minor", False), ("minor", False), ("critical", True),
    ]
    for row, lead in zip(rows[:3], ("1（重要）：业绩证明材料", "2（轻微）：投标保证金章节", "3（minor）：投标函声明引用")):
        assert row["title"].startswith(lead), row["title"]
    # 模型给了等级的行：以模型给的为准，不看标签
    given = _model_item(title="业绩证明材料主体名称与投标人名称不一致（轻微）",
                        source_quote="业绩证明材料的主体名称与投标人名称不一致")
    rows, inline = _materialize(source, validate_atomize_output({"items": [given]}, [source]).rows)
    assert inline == 0 and rows[0]["severity"] == "critical" and rows[0]["severity_inherited"] is False
    # 标签写在这一句的末尾、标题被截断没带上：看问题原文里以标题开头的那一句；别的小条的标签不算
    long_expl = ("投标文件存在以下问题：\n"
                 "- 不符合项4-1：技术文件第六章资格审查材料未按要求附上拟委任项目负责人汇总表，"
                 "项目负责人信息未在资格审查材料中汇总填报（严重程度：minor）。\n"
                 "　　- 项目负责人数量 1 人，满足要求\n"
                 "- 不符合项4-2：项目负责人身份证明材料模糊不清")
    source = _sources(_pack("C002 项目负责人检查.md", "项目负责人数量与证明材料完整性检查", long_expl, sev="critical"))[0]
    rows, inline = _materialize(source, rule_split_rows(source))
    assert inline == 1
    assert [(r["severity"], r["severity_inherited"]) for r in rows] == [("minor", False), ("critical", True)]
    assert rows[0]["title"].endswith("…")                       # 标题被截断，标签不在标题里
    # 没截断的标题不看问题描述；截断了但对不上问题描述的第一句，也不看
    assert row_inline_severity("项目负责人身份证明材料模糊", "…（严重程度：minor）") is None
    assert row_inline_severity("项目负责人身份证明材料模糊、无法辨认是否为原件…", "无关的文字（严重程度：minor）") is None
    assert continued_sentence("投标文件存在以下问题", "别的内容") == ""


def test_e2e_retro38_table_decisions_seal_conflict_and_report_sections(monkeypatch):
    _enable_severity_table(monkeypatch)
    _set_options(monkeypatch, score_table_enabled=False, grouping_enabled=False)
    client = RouterClient(routes=[("拆分规则", _retro38_atomize_answer)], default=_risk_answer("报价超最高限价"))
    report = _run(_session_factory([_retro38_results(steps=[_retro38_seal_step()])]), client)

    items = {r["title"]: r for r in report["action_checklist"]["items"]}
    # 表外的 critical 保留，并写明是按子代理的判定保留
    unseen = items[RETRO38_UNSEEN]
    assert (unseen["severity"], unseen["severity_source"], unseen["needs_confirmation"]) == ("critical", "table_unmatched", True)
    assert "按子代理判定的「严重」保留" in unseen["confirm_reason"]
    assert "seal_conflict_with" not in unseen                 # 「全文未见公章」没点文书：不硬对到某一张图
    # 行文自带「（轻微）」：不按判定表的"不一致"升成 critical
    low = items[RETRO38_LOW]
    assert (low["severity"], low["severity_source"], low["needs_confirmation"]) == ("minor", "table_low_label", False)
    assert low["severity_before_table"] == "critical" and low["severity_table_keyword"] == "不一致"
    # 只做人工确认的汇总检查项：表外、封顶 major、待确认
    over = items[RETRO38_OVER]
    assert (over["severity"], over["severity_source"], over["needs_confirmation"]) == ("major", "table_unmatched", True)
    assert over["severity_before_table"] == "critical" and "只做人工确认、按「重要」列出" in over["confirm_reason"]
    # E001 在同一份文书的图片上检出了印章：待确认并写明冲突，等级不动
    seal = items[RETRO38_SEAL]
    assert seal["severity"] == "critical" and seal["needs_confirmation"] is True and seal["seal_conflict_with"] == ["E001"]
    assert seal["confirm_reason"] == (
        f"E001 签字盖章检查在「投标-101-商务文件 第3页」的图片 page_3_img_1.jpeg 上检出印章"
        f"（章面文字「{RETRO38_BIDDER}」），与本行「未盖章 / 无印章」的结论不一致；请人工核对原件"
    )
    assert "判定表" in seal["confirm_reason_before_seal_conflict"]
    assert report["action_checklist"]["stats"]["seal_conflicts"] == 1
    assert any("E001 的印章检出结果" in d for d in report["action_checklist"]["degraded"])
    # 严重段 = 名下清单主行的最终等级：汇总条目（封顶 major）不再出现在 critical 段；
    # 条目里只列与本段等级相同的行：行文自带「（轻微）」的那一条在 minor 段另列一条
    keys = lambda sec: sorted(k for e in report["risk_sections"][sec] for k in e["item_keys"])  # noqa: E731
    assert keys("critical") == sorted([unseen["key"], seal["key"]])
    assert keys("major") == [over["key"]] and keys("minor") == [low["key"]]
    assert report["summary"]["severity_dist"] == {"critical": 1, "major": 1, "minor": 1}
    # 涉废标的两个 critical 都待确认：废标风险等级为中（表外 critical 不算已坐实）
    assert report["rejection_risk"]["level"] == "中"


def test_e2e_retro38_stage1_failure_falls_back_to_p0_rows_with_table_applied(monkeypatch):
    """原子化整体失败：清单退回检查项粒度，判定表照样定级，严重段仍与清单一致."""
    _enable_severity_table(monkeypatch)
    _set_options(monkeypatch, score_table_enabled=False, grouping_enabled=False)

    async def _boom(ctx):
        raise RuntimeError("atomize crashed")

    monkeypatch.setattr(pipeline_mod, "run_stage1", _boom)
    client = RouterClient(default=_risk_answer("报价超最高限价"))
    report = _run(_session_factory([_retro38_results()]), client)
    checklist = report["action_checklist"]
    assert checklist["mode"] == "check_item"
    by_item = {r["check_item"]: r for r in checklist["items"]}
    detail, summary = by_item[RETRO38_ITEMS[0]], by_item[RETRO38_ITEMS[1]]
    # 整个检查项合成的一行：问题描述里有好几条（其中一条带「轻微」），标签代表不了整行——按表
    assert (detail["severity"], detail["severity_source"]) == ("critical", "table")
    assert (summary["severity"], summary["severity_source"], summary["needs_confirmation"]) == ("major", "table_unmatched", True)
    keys = lambda sec: sorted(k for e in report["risk_sections"][sec] for k in e["item_keys"])  # noqa: E731
    assert keys("critical") == [detail["key"]] and keys("major") == [summary["key"]]
    assert checklist["stats"]["seal_conflicts"] == 0


# ---------------------------------------------------------------------------
# 38 号复盘 P1-3：汇总层等集群限流放行（原先写死 10 秒，等不到就退化成逐条罗列且不留说明）
# ---------------------------------------------------------------------------

import backend.services.llm_rate_limiter as limiter_mod  # noqa: E402


def _rate_gate(monkeypatch, *waits):
    """假的集群限流器：按调用顺序给出每次的等待（秒）或要抛的异常（最后一个重复使用）.
    返回记录每次调用拿到的最长等待时间的列表."""
    seen: list = []

    def factory(*args, timeout=None, **kwargs):
        seen.append(timeout)

        class _Gate:
            async def __aenter__(self):
                w = waits[min(len(seen) - 1, len(waits) - 1)]
                if isinstance(w, Exception):
                    raise w
                await asyncio.sleep(w)
                return self

            async def __aexit__(self, *exc):
                return False

        return _Gate()

    monkeypatch.setattr(limiter_mod, "acquire_llm_rate_limit", factory)
    monkeypatch.setattr(limiter_mod, "estimate_tokens_from_messages", lambda messages: 1000)
    return seen


class _TimedClient:
    def __init__(self, seconds=0.0, error=None):
        self.seconds, self.error, self.calls = seconds, error, 0

    async def generate(self, messages=None, **kwargs):
        self.calls += 1
        if self.seconds:
            await asyncio.sleep(self.seconds)
        if self.error:
            raise self.error
        return SimpleNamespace(content='{"ok": true}', usage=None)


def test_call_json_waits_for_the_rate_limit_without_spending_the_budget(monkeypatch):
    seen = _rate_gate(monkeypatch, 0.15)
    client = _TimedClient(seconds=0.02)
    llm = ConsolidationLlm(client, call_timeout=0.2, rate_limit_wait=5.0, rate_wait_total=150.0)
    budget = CallBudget(0.25)
    assert asyncio.run(llm.call_json("s", "u", budget=budget)) == {"ok": True}
    assert seen == [5.0]                       # 等限流的上限是配置的 5 秒（原先写死 10 秒）
    # 两次调用累计等了 0.3 秒，比整个阶段预算（0.25 秒）还长：等的时间不占预算，第二次照常发出
    assert asyncio.run(llm.call_json("s", "u", budget=budget)) == {"ok": True}
    assert client.calls == 2 and not budget.exhausted()
    assert llm.stats == {"calls": 2, "ok": 2, "failed": 0, "timeout": 0, "skipped": 0, "rate_limited": 0}
    assert llm.degraded_notes() == []


def test_call_json_rate_limit_timeout_is_counted_and_explained(monkeypatch):
    _rate_gate(monkeypatch, RuntimeError("LLM rate limit: timed out after 5s"))
    llm = ConsolidationLlm(_TimedClient(), call_timeout=0.2, rate_limit_wait=5.0)
    assert asyncio.run(llm.call_json("s", "u")) is None
    assert llm.stats["failed"] == 1 and llm.stats["rate_limited"] == 1
    assert llm.degraded_notes() == ["汇总层有 1 次调用等待集群限流超时，相关部分已按降级方式给出（见各阶段说明）"]
    # 模型生成阶段的异常（哪怕文案像限流）不算"等限流超时"
    _rate_gate(monkeypatch, 0)
    llm = ConsolidationLlm(_TimedClient(error=RuntimeError("LLM rate limit: upstream 429")), call_timeout=0.2)
    assert asyncio.run(llm.call_json("s", "u")) is None
    assert llm.stats["failed"] == 1 and llm.stats["rate_limited"] == 0 and llm.degraded_notes() == []


def test_rate_wait_policy_and_budget_extend(monkeypatch):
    llm = ConsolidationLlm(_TimedClient(), rate_limit_wait=90.0, rate_wait_total=150.0)
    assert llm._next_rate_wait() == 90.0
    llm._rate_waited = 100.0
    assert llm._next_rate_wait() == 50.0       # 只剩累计额度里的余额
    llm._rate_waited = 150.0
    assert llm._next_rate_wait() == 10.0       # 累计额度用完：回到 10 秒短等待
    llm._rate_waited = 400.0
    assert llm._next_rate_wait() == 10.0
    # 配置的单次等待不到 10 秒：短等待跟着配置走，不被 10 秒垫高
    llm = ConsolidationLlm(_TimedClient(), rate_limit_wait=4.0, rate_wait_total=150.0)
    assert llm._next_rate_wait() == 4.0
    llm._rate_waited = 150.0
    assert llm._next_rate_wait() == 4.0
    budget = CallBudget(0.2)
    budget.extend(0.5)
    assert 0.6 < budget.remaining() < 0.75
    budget.extend(-5)
    assert budget.remaining() > 0.55
    # 不走限流器（单测 / 开关关掉）：不碰限流器，等待上限为 0
    seen = _rate_gate(monkeypatch, 5.0)
    llm = ConsolidationLlm(_TimedClient(), use_rate_limiter=False, call_timeout=0.2, rate_limit_wait=5.0)
    assert asyncio.run(llm.call_json("s", "u")) == {"ok": True} and seen == []


def test_e2e_rate_limit_timeout_leaves_a_degraded_note(monkeypatch, tmp_path):
    """归组那次调用等不到限流：按没归组处理，并在清单的降级说明里留一句（不再静默）."""
    _enable_severity_table(monkeypatch)
    _rate_gate(monkeypatch, 0, 0, 0, RuntimeError("LLM rate limit: timed out after 90s"), 0)
    client = RouterClient()
    report = _run(_session_factory([_main_results(docs=[_tender_doc(tmp_path)])]), client)
    checklist = report["action_checklist"]
    assert "汇总层有 1 次调用等待集群限流超时，相关部分已按降级方式给出（见各阶段说明）" in checklist["degraded"]
    assert checklist["stats"]["total"] == 4 and report["schema_version"] == 2
    # 第 4 次调用是归组：等不到限流就没发给模型（对账那次照常发出），归组结果为 0
    assert client.called("归组规则") == 0 and client.called("对账规则") == 1
    assert checklist["stats"]["grouped_duplicates"] == 0
