"""提示性明细（其他观察 / 预检提示）在汇总层与总体报告里的承接（2026-12-05 用户反馈 P0-1 / P0-3）.

子代理「其他观察（非本规则范围）」小节里的条目、代码预检的兜底提示，检查项名是约定值
（HINT_CHECK_ITEMS）。它们在修改清单里照常一行一条，但不进风险条目、不计涉废标、不参与
原子化 / 判定表 / 评分证据；总体报告另以 ``hints`` 单独列出。纯函数，不依赖数据库与 LLM。
"""

from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace

from backend.agent.report_agent import (
    _assemble_fallback_report,
    _score_evidence,
    build_report_input,
    rejection_level_from_items,
)
from backend.services.review_consolidation import pipeline as pipeline_mod
from backend.services.review_consolidation import pipeline
from backend.services.review_consolidation.common import (
    PRECHECK_CHECK_ITEM,
    build_check_item_rows,
    hint_kind,
    is_hint_finding,
)
from backend.services.review_consolidation.pipeline import (
    ConsolidationContext,
    ConsolidationOptions,
    finish,
    hint_entries,
    log_line,
    p0_rows,
    run_stage1,
)
from backend.services.review_consolidation.scoring import build_score_evidence
from backend.utils.review_report_md import OBSERVATION_CHECK_ITEM

A009 = "A009 明确否决条款检查.md"
A004 = "A004 投标函检查.md"
D001 = "D001 业绩得分检查.md"
E001 = "E001 签字盖章检查.md"

# 「未加盖公章」：判定表对 A004 投标函检查会定成 critical——观察行必须不被它改写
SEAL_OBSERVATION = "第 12 页一处复印件未加盖公章，仅作提示。"
OFF = ConsolidationOptions(consolidation_enabled=False, grouping_enabled=False, score_table_enabled=False)


def _todo(name, check_items=None, *, result=None, tid=None):
    return {
        "id": tid or f"todo-{name[:4]}",
        "rule_doc_name": name,
        "status": "completed",
        "check_items": check_items,
        "result": result,
    }


def _items(*names):
    return [{"index": i + 1, "name": n, "suggested_keywords": []} for i, n in enumerate(names)]


def _finding(rule, check_item, severity, explanation, *, fid=None, suggestion=None, **kw):
    row = {
        "id": fid,
        "rule_doc_name": rule,
        "check_item_name": check_item,
        "requirement_key": "req_001",
        "requirement_content": "招标要求原文",
        "bid_content": "投标内容",
        "is_compliant": False,
        "severity": severity,
        "explanation": explanation,
        "suggestion": suggestion,
        "location_page": None,
    }
    row.update(kw)
    return row


def _observation(rule, explanation, *, fid="obs", severity="minor", **kw):
    return _finding(rule, OBSERVATION_CHECK_ITEM, severity, explanation, fid=fid, **kw)


def _precheck(rule, explanation, *, fid="pre", severity="major", **kw):
    return _finding(rule, PRECHECK_CHECK_ITEM, severity, explanation, fid=fid, **kw)


def _with_e001(todos):
    """勾选了 E001：未选 E001 时纯签章行（含观察里的）会被范围守卫滤掉，这里的用例要看的是别的事."""
    return [*todos, _todo(E001, [], tid="todo-e001")]


def _ctx(findings, todos, **kw):
    return ConsolidationContext(task_id="t-hints", todos=todos, findings=findings, options=OFF, **kw)


def _stage1(findings, todos):
    ctx = _ctx(findings, todos)
    asyncio.run(run_stage1(ctx))
    return ctx


# ---------------------------------------------------------------------------
# 种类判定与清单行
# ---------------------------------------------------------------------------

def test_hint_kind_recognizes_only_the_two_reserved_names():
    assert hint_kind(OBSERVATION_CHECK_ITEM) == "observation"
    assert hint_kind(PRECHECK_CHECK_ITEM) == "precheck"
    assert hint_kind("其他观察事项核对") is None
    assert hint_kind(None) is None and hint_kind("") is None
    assert is_hint_finding(_observation(A004, "x"))
    assert not is_hint_finding(_finding(A004, "投标函检查", "major", "x"))


def test_observation_rows_are_minor_and_carry_no_rejection_risk():
    todos = _with_e001([_todo(A009, _items("集中列出否决条款的响应检查"))])
    findings = [
        _finding(A009, "集中列出否决条款的响应检查", "critical", "承诺书I未加盖公章。", fid="f1"),
        # 子代理即便在观察里写了 critical，也只是提示
        _observation(A009, SEAL_OBSERVATION, fid="o1", severity="critical"),
    ]
    checklist = build_check_item_rows(findings, todos)
    obs = [r for r in checklist["items"] if r.get("hint") == "observation"]
    real = [r for r in checklist["items"] if not r.get("hint")]
    assert len(obs) == 1 and len(real) == 1
    row = obs[0]
    assert row["severity"] == "minor" and row["severity_source"] == "hint"
    assert row["rejection_related"] is False and row["needs_confirmation"] is False
    assert row["confirm_reason"] is None and "severity_table_keyword" not in row
    assert row["check_item"] == OBSERVATION_CHECK_ITEM and row["rule_code"] == "A009"
    assert row["title"] == "第 12 页一处复印件未加盖公章，仅作提示"
    # 普通行照旧：A009 规则直接涉废标
    assert real[0]["rejection_related"] is True and real[0]["severity"] == "critical"
    assert "severity_source" not in real[0]                     # P0 路径不跑判定表
    assert checklist["stats"] == {
        "total": 2, "critical": 1, "major": 0, "minor": 1,
        "rejection_related": 1, "needs_confirmation": 0, "grouped_duplicates": 0, "hints": 1,
    }
    # 行键唯一：观察行挂在同一规则下、检查项序号对不上（90 起）
    keys = [r["key"] for r in checklist["items"]]
    assert len(set(keys)) == 2 and all(k.startswith("A009-") for k in keys)
    assert checklist["items"][0]["key"] == "A009-01-01"        # critical 普通行排在前


def test_precheck_rows_are_capped_at_major_and_need_confirmation():
    todos = [_todo(A009, _items("集中列出否决条款的响应检查"))]
    findings = [
        _precheck(A009, "招标文件 3.5.2 条含否决条款「未按规定密封的作废标」，子代理报告未提及。",
                  fid="p1", severity="critical"),
        _precheck(A009, "次要线索。", fid="p2", severity="minor"),
    ]
    checklist = build_check_item_rows(findings, todos)
    rows = {r["source_finding_id"]: r for r in checklist["items"]}
    top = rows["p1"]
    assert top["severity"] == "major" and top["severity_source"] == "hint"
    assert top["needs_confirmation"] is True and top["hint"] == "precheck"
    assert top["confirm_reason"] and "人工确认" in top["confirm_reason"]
    assert top["rejection_related"] is False
    assert top["title"].startswith("招标文件 3.5.2 条含否决条款")
    # 代码给了更低等级的不往上调
    assert rows["p2"]["severity"] == "minor"
    assert checklist["stats"]["needs_confirmation"] == 2 and checklist["stats"]["hints"] == 2


def test_seal_observation_is_dropped_when_e001_not_selected():
    """未选 E001：观察里的纯签章条目与其他规则的纯签章行同口径，被范围守卫滤掉（签章归 E001）."""
    todos = [_todo(A004, _items("投标函检查"))]
    ctx = _stage1([_observation(A004, SEAL_OBSERVATION, severity="minor")], todos)
    assert ctx.rows == [] and ctx.stats["e001_filtered"] == 1
    # 带了 E001 就留着
    ctx = _stage1([_observation(A004, SEAL_OBSERVATION, severity="minor")], _with_e001(todos))
    assert [r["hint"] for r in ctx.rows] == ["observation"]


# ---------------------------------------------------------------------------
# 汇总层：键、模式、判定表、收尾
# ---------------------------------------------------------------------------

def test_stage1_keeps_hint_rows_with_unique_keys_and_untouched_severity():
    todos = _with_e001([
        _todo(A004, _items("投标函检查", "投标函附录逐项核对")),
        _todo(A009, _items("集中列出否决条款的响应检查")),
    ])
    findings = [
        _finding(A004, "投标函检查", "major", "投标函未注明投标有效期。", fid="f1"),
        _observation(A004, SEAL_OBSERVATION, fid="o1", severity="critical"),
        _observation(A004, "第 41 页与第 58 页的承诺书内容近似重复。", fid="o2"),
        _precheck(A009, "否决条款 3.5.2 未被覆盖。", fid="p1", severity="critical"),
    ]
    ctx = _stage1(findings, todos)
    keys = [r["key"] for r in ctx.rows]
    assert len(keys) == len(set(keys)) == 4
    by_id = {r["source_finding_id"]: r for r in ctx.rows}
    assert by_id["o1"]["severity"] == "minor" and by_id["o2"]["severity"] == "minor"
    assert by_id["p1"]["severity"] == "major" and by_id["p1"]["needs_confirmation"] is True
    assert all(by_id[k]["severity_source"] == "hint" for k in ("o1", "o2", "p1"))
    assert all("severity_table_keyword" not in by_id[k] for k in ("o1", "o2", "p1"))
    # 判定表只处理了普通行，提示行单独计数
    table = ctx.stats["severity_table"]
    assert table["hint"] == 3 and table["table"] + table["table_unmatched"] == 1
    assert by_id["f1"]["severity_source"] in ("table", "table_unmatched")

    checklist = finish(ctx, {"risk_sections": {"critical": []}, "score_items": []})
    stats = checklist["stats"]
    assert stats["total"] == 4 and stats["hints"] == 3
    assert stats["critical"] == 0 and stats["major"] == 2 and stats["minor"] == 2
    # A009 的规则级涉废标标记没有落到预检行上
    assert all(not r["rejection_related"] for r in checklist["items"] if r.get("hint"))
    assert "hints=3" in log_line(ctx, checklist)


def test_mode_ignores_hint_rows():
    todos = [_todo(A009, _items("集中列出否决条款的响应检查"))]
    ctx = _stage1([_observation(A009, "一处错别字。"), _precheck(A009, "一处疑似缺页。")], todos)
    # 只有提示行：没有模型拆分行，不记成 mixed；规则口径照常列出
    checklist = finish(ctx, {"risk_sections": {"critical": []}, "score_items": []})
    assert checklist["mode"] == "check_item"
    assert checklist["rule_modes"] == {"A009": "check_item"}


def test_hint_rows_never_backfill_rejection_related_from_risk_entries():
    """风险条目的 item_keys 指向提示行（不该发生）时，收尾也不把它标成涉废标."""
    todos = [_todo(A009, _items("集中列出否决条款的响应检查"))]
    ctx = _stage1([_precheck(A009, "含否决字样的线索。")], todos)
    key = ctx.rows[0]["key"]
    report = {"risk_sections": {"critical": [{"rejection_related": True, "item_keys": [key]}]}, "score_items": []}
    checklist = finish(ctx, report)
    assert checklist["items"][0]["rejection_related"] is False
    assert report["rejection_risk"]["level"] == "低"


def test_p0_rows_and_check_item_rows_agree_on_hints():
    todos = [_todo(A004, _items("投标函检查"))]
    findings = [_finding(A004, "投标函检查", "major", "投标函未注明投标有效期。", fid="f1"),
                _observation(A004, "一处错别字。", fid="o1")]
    rows = {(r["source_finding_id"], r["severity"], r["rejection_related"]) for r in p0_rows(_ctx(findings, todos))}
    via_p0 = {(r["source_finding_id"], r["severity"], r["rejection_related"])
              for r in build_check_item_rows(findings, todos)["items"]}
    assert rows == via_p0 == {("f1", "major", False), ("o1", "minor", False)}


def test_apply_severity_table_skips_hint_rows():
    todos = _with_e001([_todo(A004, _items("投标函检查"))])
    ctx = _stage1([_observation(A004, SEAL_OBSERVATION, severity="minor")], todos)
    row = ctx.rows[0]
    assert row["severity"] == "minor" and row["severity_source"] == "hint"
    stats = pipeline_mod.apply_severity_table([dict(row)])
    assert stats["hint"] == 1 and stats["table"] == 0 and stats["changed"] == 0


def test_pipeline_still_exports_the_helpers_report_agent_uses():
    assert callable(pipeline.hint_entries) and callable(pipeline.p0_rows)
    assert callable(pipeline.hint_row) and callable(pipeline.split_hint_packs)


# ---------------------------------------------------------------------------
# 总体报告：不进风险条目与评分证据，另列 hints
# ---------------------------------------------------------------------------

def test_build_report_input_excludes_hints_from_risk_groups():
    todos = [_todo(A009, _items("集中列出否决条款的响应检查"))]
    findings = [
        _finding(A009, "集中列出否决条款的响应检查", "critical", "承诺书I未加盖公章。", fid="f1"),
        _observation(A009, "第 12 页一处错别字。", fid="o1", severity="critical"),
        _precheck(A009, "3.5.2 否决条款疑似未响应。", fid="p1", severity="critical"),
    ]
    report_input = build_report_input(todos, findings)
    cats = {c["code"]: c for c in report_input["categories"]}
    assert list(cats) == ["A009"]
    assert [g["issue"] for g in cats["A009"]["risk_groups"]] == ["承诺书I未加盖公章。"]
    assert report_input["summary"]["severity_dist"] == {"critical": 1, "major": 0, "minor": 0}
    assert report_input["summary"]["risk_item_count"] == 1


def test_score_evidence_ignores_hints():
    summary_text = "业绩满分13分，可确认得分8分，损失5分。"
    hint_text = "其他观察：满分13分，可确认得分8分，损失5分。"
    todo = _todo(D001, _items("业绩核对", "得分汇总输出"), result={"findings": [
        _finding(D001, "得分汇总输出", "minor", summary_text, is_compliant=True),
        _observation(D001, hint_text, severity="critical"),
        _precheck(D001, "预检线索：可得分 8 分。", severity="critical"),
    ]})
    # report_agent 的得分信息来源
    assert [e["note"] for e in _score_evidence(todo)] == [summary_text]
    # 汇总层的对账证据包：findings / summary / item_titles 都不含提示行
    rows = p0_rows(_ctx(todo["result"]["findings"], [todo]))
    pack = build_score_evidence([todo], todo["result"]["findings"], rows)
    assert pack["D001"]["findings"] == []                  # 唯一的不合规明细是提示行
    assert hint_text not in pack["D001"]["summary"] and "预检线索" not in pack["D001"]["summary"]
    assert pack["D001"]["item_titles"] == []


def test_hint_entries_shape_and_primary_only():
    todos = [_todo(A009, _items("集中列出否决条款的响应检查"))]
    ctx = _stage1(
        [_observation(A009, "第 12 页一处错别字。", fid="o1"),
         _precheck(A009, "3.5.2 否决条款疑似未响应。", fid="p1")],
        todos,
    )
    next(r for r in ctx.rows if r["hint"] == "observation")["group_primary"] = False   # 同组次要行不重复列
    entries = hint_entries(ctx.rows)
    assert [e["kind"] for e in entries] == ["precheck"]
    e = entries[0]
    assert set(e) == {
        "key", "kind", "rule_code", "rule_name", "severity", "title", "problem", "fix",
        "needs_confirmation", "confirm_reason", "location_text",
    }
    assert e["rule_code"] == "A009" and e["severity"] == "major" and e["needs_confirmation"] is True
    assert e["title"] == "3.5.2 否决条款疑似未响应"
    assert hint_entries([]) == [] and hint_entries([{"key": "x"}]) == []


def test_rejection_level_only_hints_is_low():
    todos = [_todo(A009, _items("集中列出否决条款的响应检查"))]
    rows = p0_rows(_ctx([_precheck(A009, "含否决字样的线索。", severity="major")], todos))
    assert rejection_level_from_items(rows) == (
        "低", "修改清单中没有直接触及否决/废标条款的问题", "check_item",
    )


def test_fallback_report_lists_hints_in_checklist_and_report():
    todos = _with_e001([_todo(A009, _items("集中列出否决条款的响应检查"))])
    findings = [
        _finding(A009, "集中列出否决条款的响应检查", "critical", "承诺书I未加盖公章。", fid="f1"),
        _observation(A009, "第 12 页一处错别字。", fid="o1", suggestion="更正"),
    ]
    report = _assemble_fallback_report(todos, findings, None, degraded=True, score_table_enabled=False)
    checklist = report["action_checklist"]
    assert checklist["stats"]["total"] == 2 and checklist["stats"]["hints"] == 1
    hint = next(r for r in checklist["items"] if r.get("hint"))
    assert hint["severity"] == "minor" and hint["fix"] == "更正"
    # 风险条目按清单重组：只有普通行
    assert report["summary"]["risk_item_count"] == 1
    assert report["rejection_risk"]["level"] == "高"


# ---------------------------------------------------------------------------
# 编排：generate_overall_report 把 hints 挂到报告上
# ---------------------------------------------------------------------------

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


class _Client:
    """总体报告那一次 LLM 调用（汇总层全关时只有它）."""

    def __init__(self):
        self.calls = 0

    async def generate(self, messages=None, **kwargs):
        self.calls += 1
        return SimpleNamespace(
            content='{"category_summaries": {"A009": {"critical": "承诺书未盖章"}}, '
                    '"rejection_judgments": {}, "rejection_reason": "未加盖公章", "score_items": []}',
            usage=None,
        )


_USER = SimpleNamespace(id="u1", external_user_id=7, username="tester", enterprise_name="测试企业",
                        interior_user=False)


def _scripts(todos, findings):
    """generate_overall_report 里的查询顺序：task, project, todos, findings, tender_docs, 投标页数, user, agent_steps."""
    return [
        _Res(one=SimpleNamespace(id="t1", project_id="p1")),
        _Res(one=SimpleNamespace(id="p1", user_id="u1")),
        _Res(many=todos),
        _Res(many=findings),
        _Res(many=[]),
        _Res(many=[]),
        _Res(one=_USER),
        _Res(many=[]),
    ]


def test_generate_overall_report_exposes_hints(monkeypatch):
    from backend.agent import report_agent

    monkeypatch.setattr(pipeline_mod, "options_from_settings", lambda: OFF)
    todos = _with_e001([_todo(A009, _items("集中列出否决条款的响应检查"))])
    findings = [
        _finding(A009, "集中列出否决条款的响应检查", "critical", "承诺书I未加盖公章。", fid="f1"),
        _observation(A009, "第 12 页一处错别字。", fid="o1"),
        _precheck(A009, "3.5.2 否决条款疑似未响应。", fid="p1"),
    ]
    client = _Client()
    report = asyncio.run(report_agent.generate_overall_report(
        "t1", lambda: _FakeSession(_scripts(todos, findings)), llm_client=client, meter_usage=False,
    ))
    assert report is not None and client.calls == 1
    assert report["schema_version"] == 2
    assert report["summary"]["risk_item_count"] == 1
    assert report["action_checklist"]["stats"]["hints"] == 2
    # 按清单顺序（等级降序）：预检 major 在前，观察 minor 在后
    assert [(h["kind"], h["severity"]) for h in report["hints"]] == [("precheck", "major"), ("observation", "minor")]
    assert [h["key"] for h in report["hints"]] == [
        r["key"] for r in report["action_checklist"]["items"] if r.get("hint")
    ]
    # 普通行不带 hint 字段
    assert all("hint" not in r for r in report["action_checklist"]["items"] if not r.get("hint"))
    # 普通行的涉废标 critical 照常定级，提示行没有把它抬高也没有拉低
    assert report["rejection_risk"]["level"] == "高"


def test_generate_overall_report_hints_failure_does_not_break_report(monkeypatch):
    from backend.agent import report_agent

    todos = _with_e001([_todo(A009, _items("集中列出否决条款的响应检查"))])
    findings = [_finding(A009, "集中列出否决条款的响应检查", "critical", "承诺书I未加盖公章。", fid="f1")]
    monkeypatch.setattr(pipeline_mod, "options_from_settings", lambda: OFF)

    def boom(*args, **kwargs):
        raise RuntimeError("hints exploded")

    monkeypatch.setattr(pipeline_mod, "hint_entries", boom)
    report = asyncio.run(report_agent.generate_overall_report(
        "t1", lambda: _FakeSession(_scripts(todos, findings)), llm_client=_Client(), meter_usage=False,
    ))
    assert report is not None and "hints" not in report
    assert report["action_checklist"]["stats"]["total"] == 1


# ---------------------------------------------------------------------------
# PDF：清单里的提示行带标记，总体报告另出「补充提示」章
# ---------------------------------------------------------------------------

def test_pdf_marks_hint_rows_and_adds_hints_chapter():
    from backend.services.pdf_export import build_review_pdf
    from backend.services.review_consolidation.common import finalize_checklist

    todos = _with_e001([_todo(A009, _items("集中列出否决条款的响应检查"))])
    ctx = _stage1(
        [_finding(A009, "集中列出否决条款的响应检查", "critical", "承诺书I未加盖公章。", fid="f1"),
         _observation(A009, "第 12 页一处错别字。", fid="o1", suggestion="更正"),
         _precheck(A009, "3.5.2 否决条款疑似未响应。", fid="p1")],
        todos,
    )
    checklist = finalize_checklist(ctx.rows, degraded=[])
    overall = {
        "schema_version": 2, "generated_at": "2026-12-05T00:00:00+00:00", "degraded": False,
        "summary": {"category_count": 1, "check_item_count": 1, "risk_item_count": 1,
                    "severity_dist": {"critical": 1, "major": 1, "minor": 1}, "failed_categories": []},
        "rejection_risk": {"level": "高", "reason": "承诺书未加盖公章"},
        "risk_sections": {"critical": [], "major": [], "minor": []},
        "score_items": [], "hints": hint_entries(ctx.rows),
    }
    pdf_bytes = build_review_pdf(
        "提示项目", None, overall["summary"],
        [{"label": "A009 明确否决条款检查", "is_compliant": False, "non_compliant_count": 1, "findings": []}],
        overall_report=overall, checklist=checklist["items"],
    )
    assert pdf_bytes[:5] == b"%PDF-"
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(pdf_bytes))
    titles = [it.title for it in reader.outline if not isinstance(it, list)]
    assert "四、修改清单" in titles and "五、补充提示" in titles and "附录：各大类检查明细" in titles
    body = "".join("".join((p.extract_text() or "").split()) for p in reader.pages)
    # 清单：两种提示行的等级栏各带种类标记（预检提示行还带"待确认"）；补充提示章：种类 / 规则 / 内容 / 建议
    assert body.count("预检提示") >= 3 and body.count("其他观察") >= 3
    assert "3.5.2否决条款疑似未响应" in body and "更正" in body
    # 补充提示不是问题：章首说明 + 预检行"未经 AI 核实"的提醒
    assert "不是查出来的问题" in body and "未经AI核实" in body


def test_pdf_appendix_gives_hint_rows_a_readable_header_and_no_bookmark():
    """附录里的提示性明细：卡片头写「其他观察 N：起头文字」，不占书签（十几条同名书签会把目录刷屏）；普通明细照旧."""
    from backend.services.pdf_export import build_review_pdf

    def raw(check_item, explanation, severity):
        return {"check_item_name": check_item, "requirement_content": "—", "bid_content": None, "is_compliant": False,
                "severity": severity, "explanation": explanation, "suggestion": "核对", "location_page": None, "location_line": None}

    findings = [
        raw("投标函检查", "投标函未加盖公章。", "critical"),
        raw(OBSERVATION_CHECK_ITEM, "**第 12 页**一处错别字，「拟派王」应为「拟派往」，语句不通；另见第 13 页的目录页码缺失问题。", "minor"),
        raw(OBSERVATION_CHECK_ITEM, "目录未编页码，保留了模板提示。", "minor"),
    ]
    overall = {
        "schema_version": 2, "generated_at": "2026-12-05T00:00:00+00:00", "degraded": False,
        "summary": {"category_count": 1, "check_item_count": 1, "risk_item_count": 1,
                    "severity_dist": {"critical": 1, "major": 0, "minor": 0}, "failed_categories": []},
        "rejection_risk": {"level": "高", "reason": "承诺书未加盖公章"},
        "risk_sections": {"critical": [], "major": [], "minor": []},
        "score_items": [], "hints": [],
    }
    pdf_bytes = build_review_pdf(
        "附录项目", None, overall["summary"],
        [{"label": "A004 投标函检查", "is_compliant": False, "non_compliant_count": 3, "findings": findings}],
        overall_report=overall, checklist=[],
    )
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(pdf_bytes))
    titles: list = []

    def walk(items):
        for it in items:
            if isinstance(it, list):
                walk(it)
            else:
                titles.append(it.title)

    walk(reader.outline)
    assert "检查项 1：投标函检查" in titles                      # 普通明细的书签照旧
    assert not [t for t in titles if "其他观察" in t]            # 提示性明细不占书签
    body = "".join("".join((p.extract_text() or "").split()) for p in reader.pages)
    assert "其他观察2：第12页一处错别字，「拟派王」应为「拟派往」，语句不通…" in body    # 强调标记去掉了、超过 40 字取到句读
    assert "其他观察3：目录未编页码，保留了模板提示。" in body
    assert "检查项1：投标函检查|合规性：不合规（严重）" in body


def test_pdf_without_hints_has_no_hints_chapter():
    from backend.services.pdf_export import build_review_pdf

    overall = {
        "schema_version": 2, "generated_at": "2026-12-05T00:00:00+00:00", "degraded": False,
        "summary": {"category_count": 1, "check_item_count": 1, "risk_item_count": 1,
                    "severity_dist": {"critical": 1, "major": 0, "minor": 0}, "failed_categories": []},
        "rejection_risk": {"level": "高", "reason": "承诺书未加盖公章"},
        "risk_sections": {"critical": [], "major": [], "minor": []},
        "score_items": [], "hints": [],
    }
    pdf_bytes = build_review_pdf("无提示", None, overall["summary"], [], overall_report=overall, checklist=[])
    from pypdf import PdfReader
    titles = [it.title for it in PdfReader(io.BytesIO(pdf_bytes)).outline if not isinstance(it, list)]
    # 没有清单 / 评分 / 提示：三大风险节之后直接是附录
    assert titles == ["一、严重风险", "二、重要风险", "三、一般风险", "附录：各大类检查明细"]


def test_pdf_footer_export_time_is_beijing_time(monkeypatch):
    """页脚「导出于」默认取 UTC 当前时间再换成北京时间.

    以前取的是裸的 datetime.now()（服务器本地就是北京时间），被 _fmt_datetime 当成 UTC 再加 8 小时，
    页脚比实际导出时间快 8 小时（真实任务 17:21 导出，页脚写着次日 01:21）。
    """
    from datetime import datetime, timezone

    import backend.services.pdf_export as pdf_mod
    from backend.services.pdf_export import build_review_pdf

    seen_tz = []

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            seen_tz.append(tz)
            return datetime(2026, 12, 5, 9, 21, 5, tzinfo=timezone.utc)

    monkeypatch.setattr(pdf_mod, "datetime", _FakeDatetime)
    summary = {"category_count": 0, "check_item_count": 0, "risk_item_count": 0}
    pdf_bytes = build_review_pdf("页脚时间", None, summary, [], overall_report=None, checklist=[])

    from pypdf import PdfReader
    body = "".join("".join((p.extract_text() or "").split()) for p in PdfReader(io.BytesIO(pdf_bytes)).pages)
    assert seen_tz and seen_tz[0] is timezone.utc        # 要的是带时区的当前时间，不是裸的本地时间
    assert "导出于2026-12-0517:21:05" in body
    assert "2026-12-06" not in body
