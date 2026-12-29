"""跨子代理矛盾调和（doc 33 的 3.2）单测.

纯函数，不依赖数据库与 LLM。回归样例按 32 号复盘对任务 a0417208 的描述构造
（不是生产原文）：A009 只识别了 3 张营业执照里关联公司那 1 张，判"投标人名称与营业执照
不一致、弄虚作假"；同任务 B001 / C001 / A004 识别了全部 3 张，结论相反。
"""

from __future__ import annotations

import random

import pytest

from backend.services.review_consolidation.conflicts import (
    check_image_evidence,
    evidence_from_task,
    extract_attributes,
    extract_subjects,
    find_conflicts,
    image_gate_reason,
    is_accusation_row,
    needs_image_gate,
    reconcile,
)

BIDDER = "仁泰物业管理有限公司"
AFFILIATE = "仁泰建筑工程有限公司"

A009 = "A009 明确否决条款检查.md"
B001 = "B001 资格项检查.md"
C001 = "C001 重点项（加星项）检查.md"
A004 = "A004 投标函检查.md"


def _row(key, rule, title, *, severity="critical", pending=False, problem="", quote="", primary=True):
    return {
        "key": key, "rule_code": rule, "title": title, "problem": problem or title, "source_quote": quote,
        "severity": severity, "needs_confirmation": pending, "confirm_reason": None,
        "rejection_related": rule in ("A009", "B001", "C001"), "group_primary": primary, "origin": "atomic",
    }


def _todo(rule, findings, status="completed"):
    return {"rule_doc_name": rule, "status": status, "check_items": [], "result": {"findings": findings}}


def _finding(item, compliant, explanation, bid=""):
    return {"check_item_name": item, "is_compliant": compliant, "explanation": explanation, "bid_content": bid}


# a0417208 的另一半：其它大类看全了 3 张执照，给出肯定性结论
GOOD_EVIDENCE = [
    _finding("仅需图片型证明材料检查", True,
             f"经逐张识别 image_10、image_11、image_12 三张营业执照：{BIDDER}营业执照载明的名称与投标函一致；"
             f"image_12 为{AFFILIATE}的营业执照，系关联公司资质材料，不属于投标主体证照。"),
]
ACCUSATION_TITLE = f"{BIDDER}投标人名称与营业执照不一致，涉嫌弄虚作假，废标风险极高"


def _a0417208_rows():
    return [
        _row("A009-03-01", "A009", ACCUSATION_TITLE, problem="投标人名称与营业执照不一致，涉嫌弄虚作假。"),
        _row("A004-01-01", "A004", "投标函未加盖法人章", severity="major"),
    ]


def _a0417208_evidence():
    todos = [
        _todo(A009, [_finding("分散否决条款的响应检查", False, "投标人名称与营业执照不一致。")]),
        _todo(B001, GOOD_EVIDENCE),
        _todo(C001, [_finding("重点项响应情况检查", True, f"{BIDDER}的营业执照与投标函一致。")]),
        _todo(A004, [_finding("投标函填写", False, "投标函未加盖法人章。")]),
    ]
    findings = [
        {"rule_doc_name": A009, "check_item_name": "分散否决条款的响应检查", "is_compliant": False,
         "explanation": "投标人名称与营业执照不一致。"},
    ]
    return evidence_from_task(findings, todos)


# ---------------------------------------------------------------------------
# 抽取
# ---------------------------------------------------------------------------

def test_extract_subjects_strips_relation_words_and_markup():
    assert extract_subjects(f"投标人{BIDDER}的营业执照") == {BIDDER}
    assert extract_subjects(f"**{AFFILIATE}**") == {AFFILIATE}
    assert extract_subjects("某股份有限公司（有限）") == {"某股份有限公司"}
    assert extract_subjects("营业执照未提供") == set()
    # "有限公司"本身不是主体（太短）
    assert extract_subjects("有限公司") == set()


def test_extract_attributes_in_vocabulary_order():
    assert extract_attributes("营业执照与资质证书") == ["营业执照", "资质", "证书"]   # "资质证书"同时属于两类
    assert extract_attributes("营业执照") == ["营业执照"]
    assert extract_attributes("中标通知书") == ["业绩"]
    assert extract_attributes("安全生产许可证") == ["资质"]
    assert extract_attributes("签字缺失") == []


# ---------------------------------------------------------------------------
# 回归样例：a0417208
# ---------------------------------------------------------------------------

def test_a0417208_accusation_is_demoted_when_other_rules_saw_all_images():
    rows = _a0417208_rows()
    verdict = reconcile(rows, _a0417208_evidence())

    assert verdict.demoted_keys == ["A009-03-01"]
    acc = rows[0]
    # 降为 major + 待确认；原等级留档
    assert acc["severity"] == "major" and acc["severity_before_conflict"] == "critical"
    assert acc["needs_confirmation"] is True
    assert BIDDER in acc["confirm_reason"] and "营业执照" in acc["confirm_reason"]
    assert "B001" in acc["confirm_reason"] and "C001" in acc["confirm_reason"]
    # 反证方坐标：规则 + 检查项（合规结论不在清单里，没有行键可指）
    assert sorted(acc["conflicts_with"]) == sorted([
        "B001:仅需图片型证明材料检查", "C001:重点项响应情况检查",
    ])
    # 别的行不受影响
    assert rows[1]["severity"] == "major" and "conflicts_with" not in rows[1]
    # 涉废标标记保留：它仍是一条 A009 的行，只是需要人工确认
    assert acc["rejection_related"] is True
    assert "结论相反" in verdict.notes()[0] and "B001" in verdict.notes()[0] and "C001" in verdict.notes()[0]


def test_a0417208_recognizing_all_three_images_keeps_the_finding_clear():
    """子代理识别全部 3 张 → 结论正确（"混装其它法人证照"而非"名称不一致"），不触发预检."""
    rows = [_row("A009-03-01", "A009", "投标文件混装关联公司营业执照，涉嫌混装其它法人证照")]
    verdict = reconcile(rows, _a0417208_evidence())
    assert verdict.conflicts == [] and rows[0]["severity"] == "critical"
    assert "needs_confirmation" not in rows[0] or rows[0]["needs_confirmation"] is False


# ---------------------------------------------------------------------------
# 预检的匹配规则：主体 / 属性 / 相反结论各怎么判
# ---------------------------------------------------------------------------

def test_requires_all_three_subject_attribute_and_opposite_conclusion():
    # 没有主体（抽不到公司名）→ 不动
    rows = [_row("a", "A009", "投标人名称与营业执照不一致，弄虚作假")]
    ev = [e for e in _a0417208_evidence() if e.rule_code == "B001"]
    assert find_conflicts(rows, ev).conflicts == [] and find_conflicts(rows, ev).skipped == 1

    # 主体不同（反证说的是另一家公司）→ 不动
    rows = [_row("a", "A009", f"{AFFILIATE}名称与营业执照不一致，弄虚作假")]
    ev = evidence_from_task([], [_todo(B001, [_finding("x", True, f"{BIDDER}营业执照与投标函一致。")])])
    assert find_conflicts(rows, ev).conflicts == []

    # 属性不同（指控营业执照，反证说的是业绩）→ 不动
    rows = [_row("a", "A009", f"{BIDDER}名称与营业执照不一致，弄虚作假")]
    ev = evidence_from_task([], [_todo(B001, [_finding("x", True, f"{BIDDER}的业绩与合同一致。")])])
    assert find_conflicts(rows, ev).conflicts == []

    # 反证不是合规结论（别的大类也说不一致）→ 不动
    rows = [_row("a", "A009", f"{BIDDER}名称与营业执照不一致")]
    ev = evidence_from_task([], [_todo(B001, [_finding("x", False, f"{BIDDER}营业执照与投标函不一致。")])])
    assert find_conflicts(rows, ev).conflicts == []


def test_same_rule_is_not_a_witness():
    rows = [_row("A009-03-01", "A009", ACCUSATION_TITLE)]
    ev = evidence_from_task([], [_todo(A009, [_finding("汇总", True, f"{BIDDER}营业执照与投标函一致。")])])
    assert find_conflicts(rows, ev).conflicts == []


def test_affirmation_is_judged_per_clause_and_negation_wins():
    # 肯定与否定的混合句：只有肯定的半句算，否定的半句不算
    facts = evidence_from_task([], [_todo(B001, [_finding(
        "x", True, f"{BIDDER}营业执照与投标函一致，但与资质证书不一致。",
    )])])
    rows_ok = [_row("a", "A009", f"{BIDDER}名称与营业执照不一致")]
    rows_no = [_row("b", "A009", f"{BIDDER}资质与投标函不一致")]
    assert find_conflicts(rows_ok, facts).conflicts and not find_conflicts(rows_no, facts).conflicts

    # "未发现…不一致"是否定句式里的肯定结论：不算肯定（保守，宁可漏调和）
    ev = evidence_from_task([], [_todo(B001, [_finding("x", True, f"未发现{BIDDER}营业执照与投标函不一致的情形。")])])
    assert find_conflicts([_row("a", "A009", f"{BIDDER}名称与营业执照不一致")], ev).conflicts == []


def test_compliant_conclusions_from_failed_rules_are_not_trusted():
    ev = evidence_from_task([], [_todo(B001, GOOD_EVIDENCE, status="failed")])
    assert ev == []                                   # failed 大类的"合规"不收
    ev = evidence_from_task([], [_todo(B001, [_finding("x", False, "不合规说明")], status="failed")])
    assert len(ev) == 1 and ev[0].is_compliant is False   # 不合规的照收


def test_only_critical_primary_accusation_rows_are_candidates():
    ev = _a0417208_evidence()
    base = dict(title=ACCUSATION_TITLE, problem=ACCUSATION_TITLE)
    assert is_accusation_row({**base, "severity": "critical", "group_primary": True, "key": "k"})
    assert not is_accusation_row({**base, "severity": "major", "group_primary": True, "key": "k"})     # 不是 critical
    assert not is_accusation_row({**base, "severity": "critical", "group_primary": False, "key": "k"})  # 同组次要行
    assert not is_accusation_row({**base, "severity": "critical", "group_primary": True, "key": "k", "title": "",
                                  "problem": "", "source_quote": ""})                                     # 没有指控措辞
    # 有指控措辞但不是证照类属性（签章缺失）→ 不是候选
    seal = _row("s", "A009", "4 份承诺书未加盖公章", problem="4 份承诺书未加盖公章")
    assert not is_accusation_row(seal)
    # 有"不一致"但针对的是报价金额 → 不是候选
    price = _row("p", "A004", "报价大小写不一致", problem="报价大小写不一致", severity="critical")
    assert not is_accusation_row(price)


def test_already_pending_row_is_not_demoted_again():
    row = _row("A009-03-01", "A009", ACCUSATION_TITLE, pending=True)
    row["confirm_reason"] = "原件待核对"
    rows = [row]
    verdict = reconcile(rows, _a0417208_evidence())
    # 仍是 critical 才会被降；这条原本就是 critical + 待确认 → 降为 major，说明被覆盖成调和理由
    assert rows[0]["severity"] == "major" and "营业执照" in rows[0]["confirm_reason"]


def test_random_rows_never_crash_and_only_demote_matching_accusations():
    rng = random.Random(3)
    ev = _a0417208_evidence()
    subjects = [BIDDER, AFFILIATE, "别的公司有限公司", ""]
    attrs = ["营业执照", "资质证书", "业绩", "公章"]
    verdicts = []
    for i in range(1500):
        subj = rng.choice(subjects)
        attr = rng.choice(attrs)
        title = f"{subj}与{attr}{rng.choice(['不一致', '缺失', '相符'])}{rng.choice(['，弄虚作假', '', '，伪造'])}"
        rows = [_row(f"r{i}", rng.choice(["A009", "A004", "B001"]), title,
                     severity=rng.choice(["critical", "major"]), primary=rng.random() < 0.8)]
        v = reconcile(rows, ev)
        verdicts.append((rows[0], v))
    demoted = [r for r, v in verdicts if v.conflicts]
    # 被降级的必然是：critical 主行 + 主体是投标人 + 属性是营业执照
    for r in demoted:
        assert r["severity_before_conflict"] == "critical" and r["severity"] == "major"
        assert r["needs_confirmation"] is True
        assert BIDDER in r["title"] and "营业执照" in r["title"]
    assert demoted                                           # 性质测试要真的覆盖到降级路径
    # 没被降级的 critical 指控行原样不动
    untouched = [r for r, v in verdicts if not v.conflicts and r["severity"] == "critical"]
    assert untouched and all("conflicts_with" not in r for r in untouched)


def test_apply_is_robust_to_missing_rows_and_junk():
    rows = [_row("A009-03-01", "A009", ACCUSATION_TITLE), None, "junk", {"key": "x"}]
    verdict = find_conflicts([r for r in rows if isinstance(r, dict) and r.get("key") == "A009-03-01"], _a0417208_evidence())
    # verdict 指向的行在 rows 里找得到 → 正常降级；垃圾行被跳过
    from backend.services.review_consolidation.conflicts import apply_conflicts

    assert apply_conflicts(rows, verdict) == 1
    assert rows[0]["severity"] == "major"


# ---------------------------------------------------------------------------
# 图片取证完整性门禁
# ---------------------------------------------------------------------------

def _images_result(*names):
    lines = [f"投标文件章节 [3.1] 下有 {len(names)} 张图片："]
    lines += [f"  * [img_{i}] {n} — 营业执照" for i, n in enumerate(names, 1)]
    return "\n".join(lines)


def _call(name, args=None, result=None):
    return {"name": name, "arguments": args or {}, "result": result}


def test_image_gate_three_licenses_only_one_recognized_is_incomplete():
    calls = [
        _call("get_section_images", {"doc_type": "bid", "section_id": "3.1"}, _images_result("image_10.png", "image_11.png", "image_12.png")),
        _call("understand_image", {"image_path": "/ws/bid_images/image_12.png"}, "仁泰建筑工程有限公司 营业执照"),
    ]
    v = check_image_evidence(calls)
    assert not v.complete and v.listed == 3 and v.recognized == 1
    assert v.missing == ["image_10.png", "image_11.png"]
    assert "image_10.png" in v.reason and "未识别" in v.reason
    assert "只能判为待确认" in image_gate_reason(v)


def test_image_gate_all_three_recognized_is_complete():
    calls = [
        _call("get_section_images", {"doc_type": "bid", "section_id": "3.1"}, _images_result("image_10.png", "image_11.png", "image_12.png")),
        _call("understand_image", {"image_path": "/ws/bid_images/image_10.png"}, "仁泰物业管理有限公司 营业执照"),
        _call("understand_image", {"image_path": "/ws/bid_images/image_11.png"}, "仁泰物业管理有限公司 营业执照"),
        _call("understand_image", {"image_path": "/ws/bid_images/image_12.png"}, "仁泰建筑工程有限公司 营业执照"),
    ]
    v = check_image_evidence(calls)
    assert v.complete and v.listed == 3 and v.recognized == 3 and v.missing == []
    assert image_gate_reason(v).startswith("取证不完整：") is False or v.reason == ""


def test_image_gate_counts_by_filename_not_by_call_count():
    """同一张图在多个章节的列表里重复出现：按文件名集合对账，不被裸计数骗."""
    calls = [
        _call("get_section_images", {}, _images_result("image_10.png", "image_11.png")),
        _call("get_section_images", {}, _images_result("image_10.png", "image_11.png", "image_12.png")),
        _call("understand_image", {"image_path": "a/image_10.png"}),
        _call("understand_image", {"image_path": "a/image_11.png"}),
        _call("understand_image", {"image_path": "a/image_12.png"}),
        _call("understand_image", {"image_path": "a/image_10.png"}),        # 同一张重复识别
    ]
    v = check_image_evidence(calls)
    assert v.complete and (v.listed, v.recognized) == (3, 3)


def test_image_gate_tolerates_json_string_args_ocr_fallback_and_no_listing():
    calls = [
        _call("get_section_images", None, _images_result("image_10.png", "image_11.png")),
        _call("understand_image", '{"image_path": "/x/image_10.png"}'),     # arguments 是 JSON 字符串
        _call("get_image_ocr", {"image_path": "/x/image_11.png"}),          # OCR 回退也算识别
    ]
    assert check_image_evidence(calls).complete
    # 没调用过 get_section_images / 它没列出图片 → 没有知情权，不算不完整
    assert check_image_evidence([]).complete
    assert check_image_evidence([_call("get_section_images", {}, "投标文件章节 [3.1] 下无图片")]).complete
    assert check_image_evidence([_call("get_section_images", {}, ""), _call("understand_image", {}, "x")]).complete
    assert check_image_evidence([None, "junk"]).complete


def test_needs_image_gate_targets_certificate_consistency_claims_only():
    assert needs_image_gate("投标人名称与营业执照不一致，弄虚作假")
    assert needs_image_gate("资质证书系伪造")
    assert not needs_image_gate("4 份承诺书未加盖公章")
    assert not needs_image_gate("报价大小写不一致")              # 不是证照属性
    assert not needs_image_gate("")
# ---------------------------------------------------------------------------
# 接线：collect_tool_calls / reconcile_step 在 pipeline 里的行为 / 与 3.4 的联动
# ---------------------------------------------------------------------------

from backend.services.review_consolidation.pipeline import (  # noqa: E402
    ConsolidationContext,
    ConsolidationOptions,
    collect_tool_calls,
    reconcile_step,
)


def _step(todo_id, calls, results, step_number=1):
    """agent_steps 的一行：一个 LLM 步，调用与结果并存."""
    return {
        "todo_id": todo_id, "step_number": step_number, "step_type": "tool_call",
        "tool_args": {"tool_calls": calls},
        "tool_result": {"tool_results": [{"name": r[0], "result": {"status": "success", "content": r[1]}} for r in results]},
    }


def test_collect_tool_calls_aligns_calls_with_results_by_todo():
    todos = [
        {"id": "todo-a009", "rule_doc_name": A009},
        {"id": "todo-b001", "rule_doc_name": B001},
    ]
    steps = [
        _step("todo-a009",
              [{"name": "get_section_images", "arguments": {"doc_type": "bid", "section_id": "3.1"}},
               {"name": "understand_image", "arguments": {"image_path": "/x/image_12.png"}}],
              [("get_section_images", _images_result("image_10.png", "image_11.png", "image_12.png")),
               ("understand_image", "仁泰建筑工程有限公司")]),
        _step("todo-a009", [{"name": "write_file", "arguments": {"path": "r.md"}}], [("write_file", "ok")], step_number=2),
        _step("todo-b001",
              [{"name": "understand_image", "arguments": {"image_path": "/x/image_10.png"}}],
              [("understand_image", "仁泰物业管理有限公司")]),
        _step("todo-unknown", [{"name": "understand_image", "arguments": {}}], [("understand_image", "x")]),  # 对不上规则
        {"todo_id": "todo-a009", "tool_args": None, "tool_result": None},                                  # 没有工具调用
        None, "junk",
    ]
    by_rule = collect_tool_calls(steps, todos)
    assert set(by_rule) == {"A009", "B001"}
    assert [(c["name"], c["result"] is not None) for c in by_rule["A009"]] == [
        ("get_section_images", True), ("understand_image", True), ("write_file", True),
    ]
    assert "image_10.png" in by_rule["A009"][0]["result"]
    assert by_rule["A009"][1]["arguments"] == {"image_path": "/x/image_12.png"}
    assert collect_tool_calls([], todos) == {} and collect_tool_calls(steps, []) == {}


def _ctx(rows, evidence_todos=(), findings=(), tool_calls=None, **opts):
    ctx = ConsolidationContext(
        task_id="t1", todos=list(evidence_todos), findings=list(findings), rows=rows,
        options=ConsolidationOptions(**opts),
    )
    ctx.tool_calls_by_rule = tool_calls or {}
    return ctx


def test_reconcile_step_demotes_accusation_and_records_notes():
    evidence_todos = [
        _todo(A009, [_finding("分散否决条款的响应检查", False, "投标人名称与营业执照不一致。")]),
        _todo(B001, GOOD_EVIDENCE),
    ]
    rows = _a0417208_rows()
    ctx = _ctx(rows, evidence_todos)
    reconcile_step(ctx)
    assert rows[0]["severity"] == "major" and rows[0]["needs_confirmation"] is True
    assert ctx.stats["conflicts"] == 1
    assert len(ctx.degraded) == 1 and "结论相反" in ctx.degraded[0] and "A009" in ctx.degraded[0]
    assert "image_gated" not in ctx.stats                        # 没有取证数据：门禁不生效、不报数


def test_reconcile_step_image_gate_marks_pending_without_changing_severity():
    """取证不完整：只加待确认，不动等级（与"结论相反"是两回事），并记下滑取证明细."""
    calls = [
        _call("get_section_images", {}, _images_result("image_10.png", "image_11.png", "image_12.png")),
        _call("understand_image", {"image_path": "/x/image_12.png"}, "x"),
    ]
    rows = [_row("A009-03-01", "A009", ACCUSATION_TITLE)]
    ctx = _ctx(rows, tool_calls={"A009": calls})
    reconcile_step(ctx)
    assert rows[0]["severity"] == "critical"                     # 等级不动
    assert rows[0]["needs_confirmation"] is True and "image_10.png" in rows[0]["confirm_reason"]
    assert rows[0]["image_evidence"] == {
        "listed": 3, "recognized": 1, "preannotated": 0, "missing": ["image_10.png", "image_11.png"],
    }
    assert ctx.stats["image_gated"] == 1 and "取证不完整" in ctx.degraded[0]
    # "conflicts_with" not in rows[0]
    assert "conflicts_with" not in rows[0]


def test_reconcile_step_image_gate_not_applied_when_evidence_complete_or_unrelated():
    complete = [
        _call("get_section_images", {}, _images_result("image_10.png", "image_11.png")),
        _call("understand_image", {"image_path": "/x/image_10.png"}, "x"),
        _call("understand_image", {"image_path": "/x/image_11.png"}, "x"),
    ]
    rows = [_row("A009-03-01", "A009", ACCUSATION_TITLE)]
    ctx = _ctx(rows, tool_calls={"A009": complete})
    reconcile_step(ctx)
    assert rows[0]["needs_confirmation"] is False and ctx.degraded == []
    # 签章类 critical 行不走门禁
    seal = [_row("A009-01-01", "A009", "4 份承诺书未加盖公章", problem="4 份承诺书未加盖公章")]
    ctx = _ctx(seal, tool_calls={"A009": complete[:1]})
    reconcile_step(ctx)
    assert seal[0]["needs_confirmation"] is False
    # 取证数据对不上规则（别的子代理的调用）→ 不动
    rows = [_row("A009-03-01", "A009", ACCUSATION_TITLE)]
    ctx = _ctx(rows, tool_calls={"B001": complete[:1]})
    reconcile_step(ctx)
    assert rows[0]["needs_confirmation"] is False


def test_reconcile_step_conflict_takes_precedence_over_image_gate():
    """已被预检降级的行不再叠加门禁（它的 confirm_reason 写的是"结论相反"，更有信息量）."""
    calls = [_call("get_section_images", {}, _images_result("image_10.png", "image_11.png"))]
    rows = _a0417208_rows()
    ctx = _ctx(rows, [_todo(B001, GOOD_EVIDENCE)], tool_calls={"A009": calls})
    reconcile_step(ctx)
    assert "结论里是合规的" in rows[0]["confirm_reason"] and "image_evidence" not in rows[0]
    assert ctx.stats["conflicts"] == 1 and "image_gated" not in ctx.stats
    assert any("结论相反" in d for d in ctx.degraded)


def test_reconcile_step_never_raises_and_skips_when_no_rows():
    ctx = _ctx([], tool_calls={"A009": "not-a-list"})
    reconcile_step(ctx)                                          # 没有行：直接返回
    assert ctx.stats == {} and ctx.degraded == []
    rows = [_row("A009-03-01", "A009", ACCUSATION_TITLE)]
    ctx = _ctx(rows, tool_calls={"A009": "garbage"})              # 取证数据类型不对
    reconcile_step(ctx)
    assert rows[0]["needs_confirmation"] is False                # check_image_evidence 对垃圾返回 complete


def test_demotion_flows_into_rejection_level():
    """预检把涉废标 critical 降为 major + 待确认后，废标风险等级随之从高变中（3.4 联动）."""
    from backend.agent.report_agent import rejection_level_from_items

    rows = _a0417208_rows()
    assert rejection_level_from_items(rows)[0] == "高"            # 调和前：坐实的涉废标严重问题
    reconcile_step(_ctx(rows, [_todo(B001, GOOD_EVIDENCE)]))
    assert rejection_level_from_items(rows)[0] == "中"            # 调和后：只剩待确认


# ---------------------------------------------------------------------------
# 38 号复盘（2026-12-03 生产）P0-3 印章冲突 / P1-1 图片取证门禁计入预识别
# 回归样例按 12-03 任务的形状构造（单位名称为虚构）：C001 说「承诺函落款未盖章」，
# E001 在同一份技术文件第 28 页的图片上检出了投标人的公章。
# ---------------------------------------------------------------------------

from backend.services.review_consolidation.conflicts import (  # noqa: E402
    SealFact,
    find_seal_conflicts,
    seal_facts_from_tool_calls,
)

TECH_DOC = "投标-101-技术文件"                 # 图片目录名去掉时间戳
BIZ_DOC = "投标-101-商务文件"


def _seal_result(*seal_texts):
    """understand_image 返回末尾的印章检测段（baidu_ocr 的输出格式）."""
    if not seal_texts:
        return "图片文字：承诺单位（盖章）：____\n【印章检测】未检出印章"
    lines = [f"【印章检测】共检出 {len(seal_texts)} 个印章："]
    lines += [f"{i}. 红色圆形印章，置信度0.980：章面文字「{s}」" for i, s in enumerate(seal_texts, 1)]
    return "图片文字：承诺单位（盖章）：____\n" + "\n".join(lines)


def _image_call(doc, image, result, prompt=""):
    args = {"image_path": f"/ws/{doc}_20261203174237_images/{image}"}
    if prompt:
        args["prompt"] = prompt
    return _call("understand_image", args, result)


E001_CALLS = lambda: [  # noqa: E731
    _call("get_section_images", {"doc_type": "bid", "section_id": "6.1"}, _images_result("page_26_img_1.jpeg", "page_28_img_1.jpeg")),
    _image_call(TECH_DOC, "page_28_img_1.jpeg", _seal_result(BIDDER), "识别承诺函落款处的盖章情况"),
    _image_call(TECH_DOC, "page_26_img_1.jpeg", _seal_result()),                                # 未检出
    _image_call(TECH_DOC, "page_30_img_1.jpeg", _seal_result("某市行政审批服务局"), "识别审批章"),  # 审批局
    _image_call(TECH_DOC, "page_31_img_1.jpeg", "【印章检测】调用失败：quota exceeded"),          # 失败
    _image_call(TECH_DOC, "page_32_img_1.jpeg", "（连续 8 张图片未检出新印章，本卷印章识别已收敛，后续图片将跳过印章检测）"),
]


def test_seal_facts_keep_bidder_seals_only():
    facts = seal_facts_from_tool_calls(E001_CALLS())
    assert len(facts) == 1
    f = facts[0]
    assert (f.doc, f.page, f.image, f.seal_text, f.words) == (TECH_DOC, 28, "page_28_img_1.jpeg", BIDDER, ("承诺函",))
    # 与本卷已识别印章相同、不重复展开的简述行，也是这张图上检出的章
    dup = [_image_call(TECH_DOC, "page_40_img_2.jpeg",
                       "【印章检测】共检出 2 个印章：\n另有 2 个印章与本卷已识别印章一致（"
                       f"红色圆形「{BIDDER}」；红色椭圆形「{BIDDER}合同专用章」），不重复展开。", "识别投标函落款")]
    facts = seal_facts_from_tool_calls(dup)
    assert [(f.page, f.image, f.seal_text) for f in facts] == [(40, "page_40_img_2.jpeg", BIDDER)]
    # 没有文档名、页码的图片路径（docx 抽出的图）：页码为 None，照样是一条事实
    facts = seal_facts_from_tool_calls([_call("get_image_ocr", {"image_path": "/x/image_7.png"}, _seal_result(AFFILIATE))])
    assert facts == [SealFact(doc="", page=None, image="image_7.png", seal_text=AFFILIATE, words=())]
    assert seal_facts_from_tool_calls([]) == seal_facts_from_tool_calls([None, "junk"]) == []


SEAL_ROW_PROBLEM = ("投标文件技术文件第 24-25 页仅抄录承诺函正文，落款“承诺单位（盖章）：____”空白，"
                    "未填写投标人单位名称与出具日期，承诺函不具备招标文件要求的生效要素。")


def _seal_rows():
    return [
        _row("C001-02-01", "C001", "（★2 人员费用保障承诺函未按要求填写落款）", problem=SEAL_ROW_PROBLEM),
        _row("A004-01-01", "A004", "投标函未加盖法人章", severity="major"),        # 说的是另一份文书
        _row("E001-03-01", "E001", "其余落款位置均无公章", severity="critical"),    # E001 自己的行
        _row("A006-04-01", "A006", "授权委托书未填写日期", severity="minor"),       # 不是盖章问题
    ]


def test_seal_conflict_marks_pending_without_changing_severity():
    rows = _seal_rows()
    rows[0]["confirm_reason"] = "落款处字迹模糊"
    flagged = find_seal_conflicts(rows, seal_facts_from_tool_calls(E001_CALLS()))
    assert flagged == [rows[0]]
    r = rows[0]
    assert r["severity"] == "critical" and r["needs_confirmation"] is True
    assert r["seal_conflict_with"] == ["E001"]
    assert r["confirm_reason"] == (
        f"E001 签字盖章检查在「{TECH_DOC} 第28页」的图片 page_28_img_1.jpeg 上检出印章"
        f"（章面文字「{BIDDER}」），与本行「未盖章 / 无印章」的结论不一致；请人工核对原件"
    )
    assert r["confirm_reason_before_seal_conflict"] == "落款处字迹模糊"      # 原有的待确认原因留着
    for untouched in rows[1:]:
        assert "seal_conflict_with" not in untouched and untouched["needs_confirmation"] is False, untouched
    # 没有印章事实 / 事实不是投标人公章：什么都不标
    for facts in ([], seal_facts_from_tool_calls(E001_CALLS()[2:])):
        assert find_seal_conflicts(_seal_rows(), facts) == []


def test_seal_conflict_skips_compliant_statements():
    """合规说明行 / 无问题陈述行不是指控：「…不存在未加盖公章的情形」不标冲突."""
    fact = seal_facts_from_tool_calls(E001_CALLS())[0]
    note = _row("C001-02-02", "C001", "技术文件承诺函落款不存在未加盖公章的情形")
    note.update(compliant_note=True, severity_source="compliant_statement", severity="minor")
    statement = _row("C001-02-03", "C001", "技术文件承诺函落款未见公章缺失等情况")
    statement["severity_source"] = "compliant_statement"
    assert find_seal_conflicts([note, statement], [fact]) == []
    for r in (note, statement):
        assert r["needs_confirmation"] is False and "seal_conflict_with" not in r


def test_seal_conflict_matches_same_document_or_nearby_page():
    fact = seal_facts_from_tool_calls(E001_CALLS())[0]
    # 行点了另一分册：不是同一份文件
    rows = [_row("A009-03-01", "A009", "商务文件第 28 页承诺函落款处未加盖公章")]
    assert find_seal_conflicts(rows, [fact]) == []
    # 行里没点文书名：同一份文件的同一页附近（页序差 ≤ 5）才算；离得远的不算
    near = _row("A009-03-01", "A009", "技术文件第 30 页落款处未加盖公章")
    near["location"] = {"pages": [30]}
    assert find_seal_conflicts([near], [fact]) == [near]
    far = _row("A009-03-02", "A009", "技术文件第 60 页落款处未加盖公章")
    far["location"] = {"pages": [60]}
    assert find_seal_conflicts([far], [fact]) == []
    # 事实的提示词和文档名里都没点文书：行里也不点文书名，才能靠同一份文件 + 页码附近对上
    doc_only = SealFact(doc=BIZ_DOC, page=28, image="page_28_img_1.jpeg", seal_text=BIDDER, words=())
    plain = _row("A009-04-01", "A009", "商务文件第 28 页落款空白")
    plain["location"] = {"pages": [28]}
    assert find_seal_conflicts([plain], [doc_only]) == [plain]
    named = _row("A009-04-02", "A009", "商务文件第 28 页报价表落款空白")
    named["location"] = {"pages": [28]}
    assert find_seal_conflicts([named], [doc_only]) == []


def test_reconcile_step_flags_seal_conflict_and_counts():
    rows = _seal_rows()
    ctx = _ctx(rows, tool_calls={"E001": E001_CALLS()})
    reconcile_step(ctx)
    assert ctx.stats["seal_conflicts"] == 1 and rows[0]["seal_conflict_with"] == ["E001"]
    assert any("E001 的印章检出结果" in d and rows[0]["key"] in d for d in ctx.degraded)
    assert rows[0]["severity"] == "critical"
    # E001 的调用是别人的、这一行自己所属的调用里没有印章信息：不受影响
    assert "image_evidence" not in rows[0] and "image_gated" not in ctx.stats


def test_image_gate_counts_preannotated_images_as_seen():
    calls = [
        _call("get_section_images", {}, _images_result("image_10.png", "image_11.png", "image_12.png")),
        _call("understand_image", {"image_path": "/x/image_12.png"}, "x"),
    ]
    v = check_image_evidence(calls, annotated={"image_10.png", "image_11.png"})
    assert v.complete and (v.listed, v.recognized, v.preannotated) == (3, 1, 2) and v.missing == []
    # 预识别只覆盖一部分：剩下的仍是不完整
    v = check_image_evidence(calls, annotated={"image_10.png"})
    assert not v.complete and v.missing == ["image_11.png"] and (v.listed, v.recognized, v.preannotated) == (3, 1, 1)
    assert "image_11.png" in v.reason
    # 没列出过的图片名在预识别集合里：不计数
    v = check_image_evidence(calls, annotated=["image_99.png"])
    assert not v.complete and v.preannotated == 0
    assert check_image_evidence(calls, annotated=None).preannotated == 0          # 不传：回到原口径


def test_image_gate_narrows_to_images_named_in_the_row():
    calls = [
        _call("get_section_images", {}, _images_result("image_10.png", "image_11.png", "image_12.png")),
        _call("understand_image", {"image_path": "/x/image_12.png"}, "x"),
    ]
    v = check_image_evidence(calls, row_text="image_12.png 与 image_10.png 两张营业执照的名称不一致")
    assert not v.complete and v.listed == 2 and v.missing == ["image_10.png"]
    # 行文没点名图片文件：整章的图都要看过
    assert check_image_evidence(calls, row_text="营业执照与投标函的名称不一致").listed == 3


def test_reconcile_step_image_gate_counts_preannotated_images():
    calls = [
        _call("get_section_images", {}, _images_result("image_10.png", "image_11.png", "image_12.png")),
        _call("understand_image", {"image_path": "/x/image_12.png"}, "x"),
    ]
    rows = [_row("A009-03-01", "A009", ACCUSATION_TITLE)]
    ctx = _ctx(rows, tool_calls={"A009": calls})
    ctx.annotated_images = {"image_10.png", "image_11.png"}
    reconcile_step(ctx)
    assert rows[0]["needs_confirmation"] is False and "image_evidence" not in rows[0]
    assert "image_gated" not in ctx.stats and ctx.degraded == []
    # 预识别没覆盖的：照旧标待确认，image_evidence 里记下预识别了几张
    rows = [_row("A009-03-01", "A009", ACCUSATION_TITLE)]
    ctx = _ctx(rows, tool_calls={"A009": calls})
    ctx.annotated_images = {"image_10.png"}
    reconcile_step(ctx)
    assert rows[0]["image_evidence"] == {
        "listed": 3, "recognized": 1, "preannotated": 1, "missing": ["image_11.png"],
    }
