# -*- coding: utf-8 -*-
"""质检门禁扩展（2026-10-25 真实成稿复盘轮）单测：

覆盖四组修复——
① 图表编号：caption_duplication 检出 + renumber_captions 确定性重排（含重号消歧）；
② 规划图兑现：planned_chart_missing（叶子 error）/ planned_chart_on_chapter（父章 warning）；
③ 禁用词：技术用语豁免（唯一键/绝对时间/第一部分不报警）+ 残留升级 error 进 auto_fix；
④ 评分覆盖：uncovered/gate_blocking（证书类豁免）+ generate_spec 覆盖重试；
⑤ auto_fix 扩展：确定性重编号落盘 + 超稿压缩 finding（env 阈值可关）；
⑥ 章节上限（2026-11-25 生产工单）：超上限按优先级取舍而非截尾的「接线」——生成 / AI 修改 /
   接口层正确调用取舍并带出取舍记录与说明，AI 修改必须看到完整大纲。
   取舍规则本身（保护评分项章节、不制造独生连锁、新增的先让位）的随机形状性质测试在
   test_bid_wizard_spec_limit.py。同日上限自 60 调到 120，这里的「满额大纲」按常量现算。
"""
from __future__ import annotations

import json

import pytest

import backend.agent.bid_wizard_agent as wiz
from backend.agent.bid_draft_agent import OUTLINE_MAX_NODES
from backend.agent.bid_doc_checks import (
    _forbidden_residual_count,
    caption_duplication_issues,
    draft_checks,
    planned_chart_issues,
    renumber_captions,
)


def _section(node_id, content, **extra):
    base = {"node_id": node_id, "title": node_id, "content": content}
    base.update(extra)
    return base


# ---------------------------------------------------------------- ① 图表编号


def test_caption_duplication_detected_on_later_node():
    sections = [
        _section("7.1", "## 7.1\n\n表7-1 项目组织与职责表\n\n|a|\n|-|\n|1|"),
        _section("7.4", "## 7.4\n\n表7-1 测试类型与通过标准\n\n|b|\n|-|\n|2|"),
    ]
    issues = caption_duplication_issues(sections)
    assert len(issues) == 1
    assert issues[0]["node_id"] == "7.4"
    assert issues[0]["severity"] == "error"
    assert issues[0]["type"] == "caption_duplication"


def test_caption_duplication_ignores_inline_references():
    sections = [
        _section("2.1", "## 2.1\n\n表2-1 参数表\n\n|a|\n|-|\n|1|"),
        _section("2.2", "## 2.2\n\n参数定义见表2-1，本章不再单列。"),
    ]
    assert caption_duplication_issues(sections) == []


def test_renumber_fixes_duplicates_and_updates_refs():
    sections = [
        _section("5.1", "接口清单见表5-1。\n\n表5-1 接口清单\n\n|a|\n|-|\n|1|"),
        _section("5.2", "见表5-1 的兑换要素。\n\n表5-1 单点登录要素\n\n|b|\n|-|\n|2|"),
    ]
    new_sections, stats = renumber_captions(sections)
    assert stats["remapped"] == 1  # 只有重号侧题注变了号（引用按首处口径不动）
    assert caption_duplication_issues(new_sections) == []
    by_id = {s["node_id"]: s["content"] for s in new_sections}
    # 5.1 首处题注保持 5-1；5.2 重号题注顺延为 5-2，引用跟随首处口径保持 5-1
    assert "表5-1 接口清单" in by_id["5.1"]
    assert "表5-2 单点登录要素" in by_id["5.2"]
    assert "见表5-1 的兑换要素" in by_id["5.2"]
    assert "见表5-1。" in by_id["5.1"]


def test_renumber_bidfig_json_title_and_fullwidth_dash():
    sections = [
        _section("3.1", '正文。\n\n```bidfig\n{"kind":"flow","title":"图3－1 旧流程","phases":[]}\n```\n'),
        _section("3.2", '正文。\n\n```bidfig\n{"kind":"flow","title":"图3-1 新流程","phases":[]}\n```\n'),
    ]
    assert caption_duplication_issues(sections), "JSON title 内编号应识别为题注"
    new_sections, stats = renumber_captions(sections)
    assert caption_duplication_issues(new_sections) == []
    joined = "\n".join(s["content"] for s in new_sections)
    assert "图3-1 旧流程" in joined and "图3-2 新流程" in joined


def test_renumber_noop_when_clean_sequential():
    sections = [
        _section("1.1", "表1-1 甲\n\n表1-2 乙"),
        _section("1.2", "表1-3 丙"),
    ]
    new_sections, stats = renumber_captions(sections)
    assert stats["changed_nodes"] == []
    assert new_sections[0]["content"] == sections[0]["content"]


def test_normalize_figure_captions_strips_renumbers_and_removes_stray():
    """图题唯一权威（2026-10-25 复盘）：title 剥自带号+按章内顺序补号，围栏邻位冗余题注行删除。"""
    from backend.agent.bid_doc_checks import normalize_figure_captions

    sections = [
        _section("2.1", '```bidfig\n{"kind":"flow","title":"图2-1 投标业务流程","phases":[]}\n```\n\n正文见图2-1。'),
        _section("2.2", '```bidfig\n{"kind":"arch","title":"系统总体架构","layers":[]}\n```\n图2-9 冗余题注\n正文。'),
    ]
    out, stats = normalize_figure_captions(sections)
    assert '"title":"图2-1 投标业务流程"' in out[0]["content"]  # 剥旧号后按章内顺序补回同号（净不变）
    assert '"title":"图2-2 系统总体架构"' in out[1]["content"]  # 无号 title 补占位号
    assert "图2-9 冗余题注" not in out[1]["content"]  # 围栏邻位冗余题注行删除
    assert "正文见图2-1。" in out[0]["content"]  # 正文引用不动（交 renumber 收口）
    assert stats["stripped"] == 1
    assert stats["removed_lines"] == 1
    assert stats["changed_nodes"] == ["2.2"]


def test_normalize_then_renumber_restores_chapter_sequence():
    """真实复盘形态：修订章表号改乱（表1-5）+ 图题自带跨章旧号（图9-9）——
    归一+重排后全稿恢复章内顺序、零重号。"""
    from backend.agent.bid_doc_checks import normalize_figure_captions

    sections = [
        _section("1.1", "表1-1 甲\n\n|a|\n|-|\n|1|"),
        _section("1.2", '表1-5 乙\n\n|b|\n|-|\n|2|\n\n```bidfig\n{"kind":"pie","title":"图9-9 人员构成","items":[]}\n```'),
    ]
    out, _ = normalize_figure_captions(sections)
    out, stats = renumber_captions(out)
    joined = "\n".join(s["content"] for s in out)
    assert "表1-2 乙" in joined
    assert "图1-1 人员构成" in joined
    assert caption_duplication_issues(out) == []
    assert stats["remapped"] >= 1


# ---------------------------------------------------------------- ② 规划图兑现


def test_planned_chart_missing_on_leaf_is_error():
    sections = [_section("4.1", "## 4.1\n\n正文，无图。")]
    planned = {"4.1": [{"type": "mermaid", "title": "解析流程图"}]}
    issues = planned_chart_issues(sections, planned)
    assert [i["type"] for i in issues] == ["planned_chart_missing"]
    assert issues[0]["severity"] == "error"
    assert "解析流程图" in issues[0]["detail"]


def test_planned_chart_on_chapter_node_is_warning():
    sections = [_section("4", "## 4 导语"), _section("4.1", "## 4.1 正文")]
    planned = {"4": [{"type": "mermaid", "title": "总体流程图"}]}
    issues = planned_chart_issues(sections, planned)
    assert [i["type"] for i in issues] == ["planned_chart_on_chapter"]
    assert issues[0]["severity"] == "warning"


def test_planned_chart_satisfied_by_bidfig_fence():
    sections = [_section("4.1", "## 4.1\n\n```bidfig\n{\"kind\":\"flow\"}\n```\n")]
    planned = {"4.1": [{"type": "mermaid", "title": "流程图"}]}
    assert planned_chart_issues(sections, planned) == []


def test_draft_checks_error_priority_over_warning_cap():
    # 12 个 overlong warning + 1 个 caption error：error 必须在封顶结果里
    sections = [
        _section("2.1", "表2-9 甲\n\n|a|\n|-|\n|1|", word_count=9999, article_count=2, text_count=400),
        _section("2.2", "表2-9 乙\n\n|b|\n|-|\n|2|", word_count=9999, article_count=2, text_count=400),
    ]
    sections += [
        _section("3.%d" % i, "第 %d 章 正文内容填充。" % i, word_count=9999, article_count=2, text_count=400)
        for i in range(1, 11)
    ]
    checks = draft_checks(sections)
    types = [c["type"] for c in checks]
    assert "caption_duplication" in types
    assert types.count("overlong_section") <= 10


# ---------------------------------------------------------------- ③ 禁用词豁免


def test_forbidden_word_tech_exempt():
    joined = "主键为唯一键；每条记录归属唯一项目；绝对时间节点以招标文件为准；第一阶段完成部署。"
    assert _forbidden_residual_count(joined, "唯一") == (0, 2)
    assert _forbidden_residual_count(joined, "绝对") == (0, 1)
    assert _forbidden_residual_count(joined, "第一") == (0, 1)


def test_forbidden_word_residual_is_error_and_hinted():
    style_card = {"self_reference": "我方", "forbidden_words": ["唯一", "最先进"]}
    content = "我方方案是国内唯一具备该能力的方案。\n\n国内第一部分。"
    checks = draft_checks([_section("1.1", content)], style_card=style_card)
    fw = [c for c in checks if c["type"] == "forbidden_word"]
    assert fw and all(c["severity"] == "error" for c in fw)
    hint = wiz.AUTO_FIX_TYPE_HINTS.get("forbidden_word")
    assert hint and "技术术语" in hint


def test_self_praise_and_ai_flavor_markers():
    content = "本方案值得注意的一站式设计为采购人保驾护航。"
    checks = draft_checks([_section("1.1", content)])
    types = {c["type"] for c in checks}
    assert "ai_flavor" in types and "self_praise" in types


# ---------------------------------------------------------------- ④ 评分覆盖


def _scoring_items():
    return [
        {"title": "技术规范书应答", "weight": "12分", "criteria": "完全满足技术规范书得12分", "is_business": False},
        {"title": "管理体系认证证书", "weight": "6分", "criteria": "须提供证书扫描件", "is_business": False},
        {"title": "报价", "weight": "60分", "criteria": "评审价格", "is_business": True},
    ]


def _spec_covering_partial():
    return [
        {"node_id": "1", "title": "总体建设方案", "level": 1, "summary": "总体方案 响应得分点：总体建设方案"},
        {"node_id": "2", "title": "架构设计", "level": 2, "summary": "架构"},
    ]


def test_uncovered_scoring_items_excludes_business_and_covered():
    spec = [
        {"node_id": "1", "title": "总体建设方案", "level": 1, "summary": "响应得分点：总体建设方案"},
        {"node_id": "2", "title": "技术规范书逐条应答", "level": 1, "summary": "逐条应答 响应得分点：技术规范书应答"},
    ]
    uncovered = wiz.uncovered_scoring_items(spec, _scoring_items())
    assert [i["title"] for i in uncovered] == ["管理体系认证证书"]


def test_gate_blocking_excludes_certificate_like():
    blocking = wiz.gate_blocking_scoring_items(_spec_covering_partial(), {"scoring_items": _scoring_items()})
    # 技术规范书应答（未覆盖、非证书）阻断；证书类未覆盖但豁免
    assert [i["title"] for i in blocking] == ["技术规范书应答"]


@pytest.mark.asyncio
async def test_generate_spec_coverage_retry(monkeypatch):
    calls = {"n": 0}

    class _LLM:
        async def generate_json(self, system_prompt, user_prompt):
            calls["n"] += 1
            if calls["n"] == 1:
                return [
                    {"title": "总体建设方案", "level": 1, "summary": "响应得分点：总体建设方案", "article_count": 2, "text_count": 400},
                ]
            assert "技术规范书应答" in user_prompt, "重试 prompt 必须点名漏项"
            return [
                {"title": "总体建设方案", "level": 1, "summary": "响应得分点：总体建设方案", "article_count": 2, "text_count": 400},
                {"title": "技术规范书逐条应答", "level": 2, "summary": "逐条应答 响应得分点：技术规范书应答", "article_count": 2, "text_count": 400},
            ]

    analysis = {"scoring_items": [
        {"title": "技术规范书应答", "weight": "12分", "criteria": "★条款逐条应答"},
        {"title": "总体建设方案", "weight": "9分", "criteria": "内容完整"},
    ]}
    spec = await wiz.generate_spec(_LLM(), analysis=analysis, requirements_text="", material_index_text="")
    assert calls["n"] == 2
    assert not wiz.gate_blocking_scoring_items(spec, analysis)


# ---------------------------------------------------------------- ⑤ auto_fix 扩展


@pytest.fixture
def agent_factory(monkeypatch, tmp_path):
    import asyncio
    from backend.agent.bid_wizard_agent import BidWizardReviewAgent

    def make(revisions=None):
        agent = BidWizardReviewAgent(task_id="t-gate", workspace_dir=tmp_path, session_factory=None)
        monkeypatch.setattr(wiz, "WizardLLM", lambda **kwargs: object())

        async def fake_revise(self, node, **kwargs):
            new_content = (revisions or {}).get(node["node_id"])
            body = new_content if new_content is not None else kwargs["current_content"]
            import re as _re
            return {
                "node_id": node["node_id"],
                "title": node.get("title") or node["node_id"],
                "content": body,
                "word_count": len(_re.sub(r"\s", "", str(body))),
                "article_count": int(node.get("article_count") or 2),
                "text_count": int(node.get("text_count") or 400),
            }

        monkeypatch.setattr(BidWizardReviewAgent, "_revise_section", fake_revise)

        async def noop_set_status(node_id, **kwargs):
            return None

        monkeypatch.setattr(BidWizardReviewAgent, "_set_section_status", noop_set_status)
        return agent

    return make


@pytest.mark.asyncio
async def test_auto_fix_renumbers_and_persists(agent_factory, monkeypatch):
    persist = []
    agent = agent_factory()

    async def fake_persist(item, content):
        persist.append(str(item.get("node_id")))

    monkeypatch.setattr(agent, "_persist_section_content", fake_persist)
    spec = [
        {"node_id": "5.1", "title": "接口", "level": 2, "summary": "", "article_count": 2, "text_count": 200},
        {"node_id": "5.2", "title": "单点", "level": 2, "summary": "", "article_count": 2, "text_count": 200},
    ]
    sections = [
        _section("5.1", "## 5.1\n\n表5-1 接口清单\n\n|a|\n|-|\n|1|", word_count=50, article_count=2, text_count=200),
        _section("5.2", "## 5.2\n\n表5-1 单点登录\n\n|b|\n|-|\n|2|", word_count=50, article_count=2, text_count=200),
    ]
    final, checks, info = await agent.auto_fix_machine_errors(
        spec=spec, requirements={}, analysis={}, sections=sections
    )
    assert info["renumbered_nodes"] == ["5.2"]
    assert persist == ["5.2"]
    assert not [c for c in checks if c["type"] == "caption_duplication"]
    assert "表5-2 单点登录" in next(s["content"] for s in final if s["node_id"] == "5.2")


@pytest.mark.asyncio
async def test_auto_fix_compresses_overlong(agent_factory):
    long_body = "## 2.1\n\n" + "正文内容。" * 300  # ≈1500 字，规划 2×200=400 → >1.6x
    agent = agent_factory(revisions={"2.1": "## 2.1\n\n" + "精简后。" * 40})
    spec = [
        {"node_id": "2.1", "title": "架构", "level": 2, "summary": "", "article_count": 2, "text_count": 200},
    ]
    sections = [_section("2.1", long_body, word_count=len(long_body), article_count=2, text_count=200)]
    _, checks, info = await agent.auto_fix_machine_errors(
        spec=spec, requirements={}, analysis={}, sections=sections
    )
    assert "2.1" in info["compressed_nodes"]
    assert not [c for c in checks if c["type"] == "overlong_section"]


@pytest.mark.asyncio
async def test_auto_fix_overlong_env_off(agent_factory, monkeypatch):
    long_body = "## 2.1\n\n" + "正文内容。" * 300
    agent = agent_factory()
    monkeypatch.setenv("BID_WIZARD_AUTO_FIX_OVERLONG_RATIO", "0")
    spec = [{"node_id": "2.1", "title": "架构", "level": 2, "summary": "", "article_count": 2, "text_count": 200}]
    sections = [_section("2.1", long_body, word_count=len(long_body), article_count=2, text_count=200)]
    _, checks, info = await agent.auto_fix_machine_errors(
        spec=spec, requirements={}, analysis={}, sections=sections
    )
    assert info["compressed_nodes"] == []
    assert info["rounds"] == 0


@pytest.mark.asyncio
async def test_auto_fix_dispatches_forbidden_word_to_sections(tmp_path, monkeypatch):
    from backend.agent.bid_wizard_agent import BidWizardReviewAgent

    captured: dict[str, list] = {}

    async def fake_revise(self, node, **kwargs):
        captured[node["node_id"]] = kwargs["node_findings"]
        clean = "## %s\n\n我方以专属通道承载模型调用，主键为唯一键。" % node["node_id"]
        return {
            "node_id": node["node_id"],
            "title": node.get("title") or node["node_id"],
            "content": clean,
            "word_count": len(clean),
            "article_count": 2,
            "text_count": 400,
        }

    monkeypatch.setattr(BidWizardReviewAgent, "_revise_section", fake_revise)

    async def noop_status(node_id, **kwargs):
        return None

    monkeypatch.setattr(BidWizardReviewAgent, "_set_section_status", noop_status)
    agent = BidWizardReviewAgent(task_id="t-fw", workspace_dir=tmp_path, session_factory=None)
    spec = [
        {"node_id": "1.1", "title": "甲", "level": 2, "summary": "", "article_count": 2, "text_count": 400},
        {"node_id": "1.2", "title": "乙", "level": 2, "summary": "", "article_count": 2, "text_count": 400},
    ]
    sections = [
        _section("1.1", "## 1.1\n\n我方方案是国内唯一方案，数据层采用唯一键约束。", word_count=30, article_count=2, text_count=400),
        _section("1.2", "## 1.2\n\n正常内容，不含禁用词。", word_count=12, article_count=2, text_count=400),
    ]
    requirements = {"style_card": {"self_reference": "我方", "forbidden_words": ["唯一"]}}
    final, checks, info = await agent.auto_fix_machine_errors(
        spec=spec, requirements=requirements, analysis={}, sections=sections
    )
    assert "1.1" in captured and "1.2" not in captured
    assert any("唯一" in str(f.get("issue")) for f in captured["1.1"])
    assert not [c for c in checks if c["type"] == "forbidden_word"]
    assert info["remaining_errors"] == 0


async def _noop_coro():
    return None


# ---------------------------------------------------------------- ⑥ 大纲章节上限（2026-11-25 生产工单）
#
# 工单：AI 生成的大纲超过 60 个节点，V1 normalize_outline 按位置截尾，把排在最后的三个评分项
# 响应章整章丢掉 → 确认门禁永远 422；AI 修改又把当前大纲截在 1.6 万字外、结果再次截尾。
# 这里只测「接线」：生成 / AI 修改 / 接口层是否正确调用取舍并把结果带出来。
# 取舍规则本身（保护评分项章节、不制造独生连锁、新增的先让位…）由
# test_bid_wizard_spec_limit.py 的随机形状性质测试覆盖，那里不靠手写期望值。


def _outline_node(title, level, summary=""):
    return {"title": title, "level": level, "summary": summary, "article_count": 1, "text_count": 400}


def _titles(nodes):
    return [node["title"] for node in nodes]


# 一级章各带两个二级小节，三个一章正好凑成满额大纲。上限不是 3 的倍数时（500 = 3 × 166 + 2），
# 多出来的名额给第 0 章加小节——不产生会被脱独生逻辑并掉的独生章节
_FULL_CHAPTERS = OUTLINE_MAX_NODES // 3
_PAD_CHILDREN = 2 + OUTLINE_MAX_NODES % 3


def _wide_outline(prefix, extra=()):
    """_FULL_CHAPTERS 个一级章各带 2 个二级小节（共 OUTLINE_MAX_NODES 个，无独生）+ 追加章节。"""
    nodes = []
    for index in range(_FULL_CHAPTERS):
        nodes.append(_outline_node(f"{prefix}{index}", 1))
        for name in "甲乙丙丁"[: _PAD_CHILDREN if index == 0 else 2]:
            nodes.append(_outline_node(f"{prefix}{index}{name}", 2))
    return nodes + list(extra)


# 每个评分项都由「追加在末尾的新章节」响应——即工单里被截掉的那种章节
_COVERAGE_EXTRA = (
    _outline_node("维保期承诺", 1, "延长维保期，响应得分点：维保期承诺"),
    _outline_node("响应文件制作", 1, "目录与索引编排，响应得分点：响应文件制作"),
    _outline_node("供应商后评估配合", 1, "配合采购人后评估，响应得分点：供应商后评估"),
)
# 评分台账照工单登记三项——它们都只由追加的新章节响应，取舍时全部受保护。
# （若少登记一项，对应章节就只是普通新增节点、可以安全让位，断言自然不成立。）
_ANALYSIS = {
    "scoring_items": [
        {"title": "维保期承诺", "weight": "2分", "criteria": "承诺延长维保期得2分"},
        {"title": "响应文件制作", "weight": "1分", "criteria": "目录索引编排清楚得满分"},
        {"title": "供应商后评估", "weight": "3分", "criteria": "有上一年度后评估评分的按比例计算"},
    ]
}


@pytest.mark.asyncio
async def test_generate_spec_fits_over_limit_outline_instead_of_tail_cut():
    """工单回归：末尾的评分项响应章不再被截掉，门禁通过，取舍记录带出被去掉的章节。"""
    calls = []

    class _LLM:
        async def generate_json(self, system_prompt, user_prompt):
            calls.append(user_prompt)
            return _wide_outline("章", _COVERAGE_EXTRA)

    report = wiz.SpecFitReport()
    spec = await wiz.generate_spec(
        _LLM(), analysis=_ANALYSIS, requirements_text="", material_index_text="", report=report
    )
    assert len(calls) == 1  # 覆盖齐全，不再触发覆盖重试
    assert len(spec) == OUTLINE_MAX_NODES
    assert {"维保期承诺", "响应文件制作", "供应商后评估配合"} <= set(_titles(spec))
    assert not wiz.gate_blocking_scoring_items(spec, _ANALYSIS)
    assert report.overflow == 3 and len(report.dropped_titles) == 3  # 腾 3 个就去 3 个，不超删
    assert not set(report.dropped_titles) & {node["title"] for node in _COVERAGE_EXTRA}
    assert "比上限多 3 个" in report.notice

    # 对照：修复前的归一路径把这几章截掉，门禁正好拦住它们
    old = wiz.normalize_spec(_wide_outline("章", _COVERAGE_EXTRA))
    assert "维保期承诺" not in _titles(old)
    assert [item["title"] for item in wiz.gate_blocking_scoring_items(old, _ANALYSIS)] == [
        "维保期承诺", "响应文件制作", "供应商后评估",
    ]


@pytest.mark.asyncio
async def test_outline_limit_raised_without_changing_generation_size():
    """系统上限管「最多能有多少章」：V1 内核（向导复用）与 V1 接口层那份独立副本必须一致；前端
    bidWizard.ts 的同名常量与之对应（改这里必须同步改那里）。2026-11-25 自 60 调到 120，
    2026-12-09 自 120 调到 500（生成与审读的章节数上限扩到 500）。

    生成规模不随上限走：真实模型把提示词里的上限当目标凑满（写 60 恰好输出 60 个节点），
    所以单次调用生成的章数上限（SPEC_PASS_MAX_NODES）仍是 60，V1 提示词同理；规划上限
    SPEC_PLAN_MAX_NODES 是分段扩写后允许的总章数。工单当天的 63 个节点在新上限下原样保留，
    排在最后的评分项响应章不再被截尾。
    """
    from pydantic import ValidationError

    from backend.agent import bid_draft_agent
    from backend.schemas import bid_draft

    assert OUTLINE_MAX_NODES == 500 and wiz.SPEC_PLAN_MAX_NODES == 500
    assert wiz.SPEC_PASS_MAX_NODES == 60 and wiz.SPEC_PASS_MAX_NODES < wiz.SPEC_PLAN_MAX_NODES
    assert bid_draft.OUTLINE_MAX_NODES == OUTLINE_MAX_NODES

    incident = [  # 20 个一级章各带两个二级小节 + 追加在末尾的三个评分项响应章 = 63 个
        node
        for index in range(20)
        for node in (_outline_node(f"章{index}", 1), _outline_node(f"章{index}甲", 2), _outline_node(f"章{index}乙", 2))
    ] + list(_COVERAGE_EXTRA)
    assert len(incident) == 63
    assert "不超过 60 个章节" in bid_draft_agent.OUTLINE_USER_TEMPLATE  # V1 的规划口径不随上限走
    kept = bid_draft_agent.normalize_outline(incident)
    assert len(kept) == 63 and {"维保期承诺", "响应文件制作", "供应商后评估配合"} <= set(_titles(kept))

    # 向导生成：提示词按规划上限写，模型超出的节点不取舍、原样保留，门禁通过
    calls = []

    class _LLM:
        async def generate_json(self, system_prompt, user_prompt):
            calls.append(user_prompt)
            return [dict(node) for node in incident]

    report = wiz.SpecFitReport()
    spec = await wiz.generate_spec(
        _LLM(), analysis=_ANALYSIS, requirements_text="", material_index_text="", report=report
    )
    assert len(calls) == 1 and "不超过 60 个节点" in calls[0]
    assert len(spec) == 63 and report.overflow == 0 and report.notice == ""
    assert not wiz.gate_blocking_scoring_items(spec, _ANALYSIS)

    # V1 接口层：用户自带的 500 章大纲收下，501 章拒
    outline = [{"title": f"章{index}", "level": 1} for index in range(OUTLINE_MAX_NODES)]
    accepted = bid_draft.BidDraftTaskCreate(project_id="p", tender_document_id="t", outline=outline)
    assert len(accepted.outline) == OUTLINE_MAX_NODES
    with pytest.raises(ValidationError):
        bid_draft.BidDraftTaskCreate(
            project_id="p", tender_document_id="t", outline=outline + [{"title": "超了", "level": 1}]
        )


@pytest.mark.asyncio
async def test_generate_spec_within_limit_reports_nothing():
    """不超限：不取舍、说明为空——普通大纲的生成结果与修复前逐字节一致。"""
    # 取到第 12 章末尾（第 0 章因凑整多带小节），不在章节中间截断
    within_limit = _wide_outline("章", _COVERAGE_EXTRA)[: (1 + _PAD_CHILDREN) + 12 * 3]
    outputs = [within_limit]

    class _LLM:
        async def generate_json(self, system_prompt, user_prompt):
            return outputs.pop(0)

    report = wiz.SpecFitReport()
    spec = await wiz.generate_spec(
        _LLM(), analysis={}, requirements_text="", material_index_text="", report=report
    )
    assert len(spec) == len(within_limit) == 41 and report.overflow == 0 and report.notice == ""


@pytest.mark.asyncio
async def test_generate_spec_report_follows_the_accepted_pass():
    """重试轮替换首轮时，取舍记录跟着换成被采纳那一轮的。"""
    outputs = [_wide_outline("首轮"), _wide_outline("二轮", _COVERAGE_EXTRA)]

    class _LLM:
        async def generate_json(self, system_prompt, user_prompt):
            return outputs.pop(0)

    report = wiz.SpecFitReport()
    await wiz.generate_spec(
        _LLM(), analysis=_ANALYSIS, requirements_text="", material_index_text="", report=report
    )
    assert report.overflow == 3 and all(title.startswith("二轮") for title in report.dropped_titles)


def _big_current_spec():
    """满额（OUTLINE_MAX_NODES 章）、JSON 远超旧的 1.6 万字预算；每个一级章带两个二级小节（无独生）。"""
    spec = []
    for index in range(_FULL_CHAPTERS):
        spec.append({"title": f"第{index}章", "level": 1, "summary": "章摘要" * 100, "article_count": 1, "text_count": 400, "charts": None})
        for name in "甲乙丙丁"[: _PAD_CHILDREN if index == 0 else 2]:
            spec.append({"title": f"第{index}节{name}", "level": 2, "summary": "节摘要" * 100, "article_count": 1, "text_count": 400, "charts": None})
    spec[-2]["summary"] = "END-MARKER-末节摘要" + "节摘要" * 100
    return spec


@pytest.mark.asyncio
async def test_revise_spec_sees_whole_outline():
    """AI 修改：模型必须看到完整大纲（含最后一个节点）。工单里大纲 1.75 万字被截在 1.6 万字，
    模型每次修订都在凭印象重写看不到的第 9 章子树。"""
    current = _big_current_spec()
    assert len(json.dumps(current, ensure_ascii=False)) > 16_000
    captured = {}

    class _LLM:
        async def generate_json(self, system_prompt, user_prompt):
            captured["prompt"] = user_prompt
            return [dict(node) for node in current]

    await wiz.revise_spec(_LLM(), current_spec=current, instruction="看看")
    assert "END-MARKER-末节摘要" in captured["prompt"]
    assert json.dumps(current, ensure_ascii=False) in captured["prompt"]


@pytest.mark.asyncio
async def test_revise_spec_refuses_when_outline_cannot_be_shown_in_full(monkeypatch):
    """装不下就拒绝（整份重写协议不能喂半份大纲），且不调模型。"""
    current = _big_current_spec()
    monkeypatch.setattr(wiz, "REVISE_SPEC_CONTEXT_MAX_CHARS", 1_000)

    class _LLM:
        async def generate_json(self, system_prompt, user_prompt):
            raise AssertionError("不应调用模型")

    with pytest.raises(ValueError, match="当前大纲篇幅过长"):
        await wiz.revise_spec(_LLM(), current_spec=current, instruction="改一下")


@pytest.mark.asyncio
async def test_revise_spec_fits_overflow_and_yields_added_expansions_first():
    """模型给每个新增章节都展开子小节（真实模型实测的行为）：新增的展开小节全部先让位，
    评分项章节保住，门禁通过。"""
    current = _big_current_spec()
    expanded = []
    for chapter in _COVERAGE_EXTRA:
        expanded += [
            dict(chapter),
            _outline_node(chapter["title"] + "细则一", 2),
            _outline_node(chapter["title"] + "细则二", 2),
        ]

    class _LLM:
        async def generate_json(self, system_prompt, user_prompt):
            return [dict(node) for node in current] + expanded

    report = wiz.SpecFitReport()
    spec = await wiz.revise_spec(
        _LLM(), current_spec=current, instruction="补上评分项响应章节", analysis=_ANALYSIS, report=report
    )
    assert len(spec) == OUTLINE_MAX_NODES
    assert {"维保期承诺", "响应文件制作", "供应商后评估配合"} <= set(_titles(spec))
    assert not wiz.gate_blocking_scoring_items(spec, _ANALYSIS)
    assert report.overflow == 9
    # 6 个新增的展开小节全部先让位；还差 3 个名额才动原有的——且动的是末尾一整章
    # （一级章连同它的两个子节成组去掉，不留会被脱独生连锁合并的独生）
    assert report.dropped_added == 6
    assert sorted(title for title in report.dropped_titles if "细则" in title) == sorted(
        f"{chapter['title']}细则{suffix}" for chapter in _COVERAGE_EXTRA for suffix in ("一", "二")
    )
    assert report.merged_titles == []  # 没有制造连锁：保留下来的原有章节一个不少
    assert "先去掉 AI 本次新增的 6 个小节，再去掉层级最深的 3 个原有小节" in report.notice


@pytest.mark.asyncio
async def test_revise_spec_reports_merged_existing_chapters():
    """整份重写协议下，模型会靠合并原有小节腾名额（真实模型实测，满额大纲上每轮 6~10 个）。
    合并本身合理，但必须让用户看得见：响应点名哪些原有章节不再独立成章。"""
    current = wiz.normalize_spec(
        [node for index in range(10) for node in (
            _outline_node(f"章{index}", 1, "导语"),
            _outline_node(f"节{index}甲", 2),
            _outline_node(f"节{index}乙", 2),
        )]
    )  # 30 章、无独生
    # 模型把「章0」的两个子节并进「章0」
    merged_output = [_outline_node("章0", 1, "导语；节0甲；节0乙")] + [dict(node) for node in current[3:]]

    class _LLM:
        async def generate_json(self, system_prompt, user_prompt):
            return merged_output

    report = wiz.SpecFitReport()
    await wiz.revise_spec(_LLM(), current_spec=current, instruction="精简一下", report=report)
    assert report.merged_titles == ["节0甲", "节0乙"]
    notice = report.merged_notice
    assert "AI 修改把原有 2 个小节并入了各自的上级章节" in notice
    assert "「节0甲」、「节0乙」" in notice and "「回退 AI 修订」" in notice
    assert "章0" not in notice  # 仍在的章节不报


@pytest.mark.asyncio
async def test_revise_spec_untouched_outline_reports_nothing():
    """修订没有增减原有章节、也没取舍：两种说明都为空（普通大纲上的 AI 修改不该弹提示）。"""
    current = wiz.normalize_spec(
        [node for index in range(10) for node in (
            _outline_node(f"章{index}", 1, "导语"),
            _outline_node(f"节{index}甲", 2),
            _outline_node(f"节{index}乙", 2),
        )]
    )

    class _LLM:
        async def generate_json(self, system_prompt, user_prompt):
            nodes = [dict(node) for node in current]
            nodes[0]["summary"] = "按用户指令改写的摘要"
            return nodes

    report = wiz.SpecFitReport()
    await wiz.revise_spec(_LLM(), current_spec=current, instruction="改一下导语", report=report)
    assert report.notice == "" and report.merged_notice == ""


def test_revise_quota_note_only_near_the_limit():
    """章节配额说明只在大纲离上限不超过 10 个余量时注入；余量充足时 prompt 与加占位符之前逐字节一致。
    真实模型实测：满额大纲上不告诉它有上限，它为一条指令铺开 22 个新节点。"""
    assert wiz.revise_quota_note(_wide_outline("章")[:30]) == ""
    limit, headroom = OUTLINE_MAX_NODES, wiz.REVISE_QUOTA_NOTE_HEADROOM
    flat = [_outline_node(f"章{index}", 1) for index in range(limit)]
    assert wiz.revise_quota_note(flat[: limit - headroom - 1]) == ""  # 余量刚好大于 headroom：不注入
    note = wiz.revise_quota_note(flat[: limit - headroom])  # 余量正好等于 headroom：注入
    assert f"当前大纲共 {limit - headroom} 个章节，上限 {limit} 个" in note
    assert "现有章节尽量原样保留" in note and "不要为新章节展开子小节" in note
    assert f"当前大纲共 {limit} 个章节，上限 {limit} 个" in wiz.revise_quota_note(_big_current_spec())


@pytest.mark.asyncio
async def test_revise_prompt_carries_quota_note_only_near_the_limit():
    captured = {}

    class _LLM:
        async def generate_json(self, system_prompt, user_prompt):
            captured["prompt"] = user_prompt
            return [_outline_node("总体方案", 1), _outline_node("架构", 2), _outline_node("安全", 2)]

    await wiz.revise_spec(_LLM(), current_spec=_wide_outline("章")[:5], instruction="改一下")
    assert "章节配额" not in captured["prompt"]
    assert "自行规划）\n\n用户修改指令：" in captured["prompt"]  # 占位行为空，不留痕迹

    await wiz.revise_spec(_LLM(), current_spec=_big_current_spec(), instruction="改一下")
    assert (
        "自行规划）\n\n章节配额（系统限制）：当前大纲共 %d 个章节，上限 %d 个"
        % (OUTLINE_MAX_NODES, OUTLINE_MAX_NODES)
    ) in captured["prompt"]


@pytest.mark.asyncio
async def test_revise_prompt_names_uncovered_scoring_items_verbatim():
    """修订提示词列出尚未被大纲响应的评分项、要求原样点名（真实模型实测：让它补「响应文件制作」，
    它起名「响应文件编制…」，章节补上了门禁却照样拦）。没有未响应项时提示词逐字节不变。"""
    captured = {}

    class _LLM:
        async def generate_json(self, system_prompt, user_prompt):
            captured["prompt"] = user_prompt
            return [_outline_node("总体方案", 1), _outline_node("架构", 2), _outline_node("安全", 2)]

    NL = chr(10)  # 换行符不入字面量，避免补丁脚本的转义层级问题
    original_tail = NL.join(["自行规划）", "", "用户修改指令：", "改一下", "", "请输出调整后的完整 Spec"])
    untouched = wiz.normalize_spec([dict(node) for node in _wide_outline("章")[:30]])

    # 没有评分台账 / 评分项已全部响应：不提，提示词与加入该提醒之前逐字节一致
    await wiz.revise_spec(_LLM(), current_spec=untouched, instruction="改一下", analysis={})
    assert "尚未被大纲响应" not in captured["prompt"] and original_tail in captured["prompt"]
    covered = wiz.normalize_spec(
        [dict(node) for node in _wide_outline("章", _COVERAGE_EXTRA)[:30] + list(_COVERAGE_EXTRA)]
    )
    await wiz.revise_spec(_LLM(), current_spec=covered, instruction="改一下", analysis=_ANALYSIS)
    assert "尚未被大纲响应" not in captured["prompt"] and original_tail in captured["prompt"]

    # 有未响应的：紧跟用户指令列出，名称照台账原文
    await wiz.revise_spec(_LLM(), current_spec=untouched, instruction="改一下", analysis=_ANALYSIS)
    head, _, tail = captured["prompt"].partition(NL.join(["用户修改指令：", "改一下"]))
    assert "尚未被大纲响应" not in head
    assert tail.startswith(NL.join(["", "", "尚未被大纲响应的技术评分项"]))
    assert "- 响应得分点：维保期承诺" in tail and "- 响应得分点：响应文件制作" in tail
    assert "不得改写" in tail
    # 说明末行与「请输出…」之间正好一个空行（与模板原有的分隔一致）
    assert NL.join(["- 响应得分点：供应商后评估", "", "请输出调整后的完整 Spec"]) in tail


def test_outline_limit_and_coverage_gate_messages():
    message = wiz.outline_limit_message(OUTLINE_MAX_NODES + 1)
    assert f"当前 {OUTLINE_MAX_NODES + 1} 个" in message and "请先删除或合并 1 个章节再保存" in message

    blocking = [{"title": "维保期承诺", "weight": "2分"}, {"title": "响应文件制作", "weight": "1分"}]
    sparse = wiz.spec_coverage_gate_message(blocking, 12)
    assert "「维保期承诺」2分、「响应文件制作」1分" in sparse
    assert "原样写出评分项名称（如「响应得分点：维保期承诺」）" in sparse
    assert "「AI 修改」" in sparse and "上限" not in sparse

    # 大纲满额时不能再叫用户「手动添加章节」——那正是工单里撞保存 422 的路径
    full = wiz.spec_coverage_gate_message(blocking, OUTLINE_MAX_NODES)
    assert f"大纲已达 {OUTLINE_MAX_NODES} 个章节上限，添加前请先删除或合并同等数量的章节" in full
    assert "「AI 修改」" not in full

    many = [{"title": f"项{index}", "weight": "1分"} for index in range(7)]
    message = wiz.spec_coverage_gate_message(many, 3)
    assert "等 7 项" in message and "「项4」" in message and "项5" not in message
