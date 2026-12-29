"""OverallReportAgent 纯函数单测：输入组装 / 评级矩阵 / 报告组装与降级 / JSON 解析.

不依赖数据库与 LLM——build_report_input / assemble_report / compute_rejection_risk
均为纯函数，LLM 部分通过注入输出 dict 验证校验与降级路径。
"""

import io

from backend.agent.report_agent import (
    REJECTION_RULE_DOC_CODES,
    _final_severity_by_group,
    _parse_json,
    assemble_report,
    build_report_input,
    compute_rejection_risk,
)


def _todo(name, status="completed", check_items=None, result=None):
    return {
        "rule_doc_name": name,
        "status": status,
        "check_items": check_items or [{"index": 1, "name": "x"}],
        "result": result,
    }


def _finding(rule_doc, check_item, severity, explanation="问题说明", compliant=False, **kw):
    return {
        "rule_doc_name": rule_doc,
        "check_item_name": check_item,
        "requirement_key": f"req_{abs(hash(check_item)) % 1000}",
        "requirement_content": kw.get("requirement", "招标要求原文"),
        "is_compliant": compliant,
        "severity": severity,
        "explanation": explanation,
        "location_page": None,
        "location_line": None,
        "suggestion": None,
    }


# ---------------------------------------------------------------------------
# build_report_input
# ---------------------------------------------------------------------------

def test_build_input_groups_and_dedup_by_check_item():
    todos = [
        _todo("A009 明确否决条款检查.md", check_items=[{"index": 1}, {"index": 2}]),
        _todo("A004 投标函检查.md", check_items=[{"index": 1}]),
    ]
    findings = [
        # 同一检查项两条 finding → 合并为一组，取更重等级
        _finding("A009 明确否决条款检查.md", "集中列出否决条款的响应检查", "major", "承诺函仅响应3/5项"),
        _finding("A009 明确否决条款检查.md", "集中列出否决条款的响应检查", "critical", "承诺函仅响应3/5项"),
        _finding("A004 投标函检查.md", "投标函填写", "minor", "金额大小写不一致"),
        # 合规项应被忽略
        _finding("A004 投标函检查.md", "已合规项", "minor", compliant=True),
    ]
    report_input = build_report_input(todos, findings)

    assert report_input["summary"]["category_count"] == 2
    assert report_input["summary"]["check_item_count"] == 3
    assert report_input["summary"]["risk_item_count"] == 2
    assert report_input["summary"]["severity_dist"] == {"critical": 1, "major": 0, "minor": 1}

    by_code = {c["code"]: c for c in report_input["categories"]}
    assert by_code["A009"]["risk_groups"][0]["severity"] == "critical"
    assert by_code["A009"]["risk_groups"][0]["count"] == 2
    assert by_code["A009"]["rejection_by_rule"] is True
    assert by_code["A004"]["rejection_by_rule"] is False
    # 风险项 id 按大类编码统一编号
    assert by_code["A009"]["risk_groups"][0]["id"] == "A009#1"


def test_build_input_normalizes_unknown_severity_to_major():
    todos = [_todo("A010 标点检查.md")]
    findings = [_finding("A010 标点检查.md", "标点规范", "weird-level")]
    report_input = build_report_input(todos, findings)
    assert report_input["categories"][0]["risk_groups"][0]["severity"] == "major"


def test_build_input_collects_failed_categories_and_score_evidence():
    todos = [
        _todo("A003 基本招标要求符合性检查.md", status="failed"),
        _todo(
            "D001 业绩得分检查.md",
            result={"findings": [
                {"check_item_name": "业绩汇总表检查", "explanation": "业绩满分 8 分，可得 5 分，损失 3 分", "is_compliant": True},
                {"check_item_name": "证明材料", "explanation": "1 项框架合同缺订单", "is_compliant": False},
            ]},
        ),
    ]
    report_input = build_report_input(todos, [])
    assert report_input["summary"]["failed_categories"] == ["A003 基本招标要求符合性检查"]
    by_code = {c["code"]: c for c in report_input["categories"]}
    assert by_code["D001"]["is_scoring"] is True
    assert len(by_code["D001"]["score_evidence"]) == 2
    assert by_code["D001"]["score_evidence"][0]["note"].startswith("业绩满分")


def test_build_input_includes_findings_without_todo():
    findings = [_finding("Z999 未注册大类.md", "检查项", "major")]
    report_input = build_report_input([], findings)
    assert report_input["categories"][0]["code"] == "Z999"
    assert report_input["summary"]["category_count"] == 0
    assert report_input["summary"]["risk_item_count"] == 1


# ---------------------------------------------------------------------------
# 评级矩阵
# ---------------------------------------------------------------------------

def _sections(critical_entries=(), major_entries=(), minor_entries=()):
    return {
        "critical": list(critical_entries),
        "major": list(major_entries),
        "minor": list(minor_entries),
    }


def test_rating_high_when_rejection_related_critical():
    sections = _sections(critical_entries=[
        {"rule_doc": "A009 明确否决条款检查", "count": 2, "rejection_related": True},
    ])
    level, reason = compute_rejection_risk(sections, None)
    assert level == "高"
    assert "废标" in reason or "否决" in reason


def test_rating_medium_when_critical_but_no_rejection():
    sections = _sections(
        critical_entries=[{"rule_doc": "A010 标点检查", "count": 1, "rejection_related": False}],
        major_entries=[{"rule_doc": "A008 投标报价检查", "count": 2}],
    )
    level, _ = compute_rejection_risk(sections, None)
    assert level == "中"


def test_rating_medium_when_major_only():
    sections = _sections(major_entries=[{"rule_doc": "A008 投标报价检查", "count": 1}])
    level, _ = compute_rejection_risk(sections, None)
    assert level == "中"


def test_rating_low_when_minor_only_or_clean():
    assert compute_rejection_risk(_sections(minor_entries=[{"count": 3}]), None)[0] == "低"
    assert compute_rejection_risk(_sections(), None)[0] == "低"


# ---------------------------------------------------------------------------
# assemble_report：LLM 校验 / 降级 / 评分过滤
# ---------------------------------------------------------------------------

def _sample_input():
    todos = [
        _todo("A009 明确否决条款检查.md"),
        _todo("A004 投标函检查.md"),
        _todo("D001 业绩得分检查.md"),
    ]
    findings = [
        _finding("A009 明确否决条款检查.md", "否决条款响应", "critical", "承诺函仅响应3/5项"),
        _finding("A004 投标函检查.md", "投标函盖章", "critical", "投标函未加盖法人章"),
        _finding("A004 投标函检查.md", "报价一致性", "major", "大小写不一致"),
    ]
    return build_report_input(todos, findings)


def test_assemble_uses_llm_summary_and_rejection_judgment():
    llm_output = {
        "category_summaries": {
            "A009": {"critical": "集中否决条款承诺函仅响应3项、遗漏2项"},
            "A004": {"critical": "投标函未按要求加盖法人章", "major": "报价大小写不一致"},
        },
        # A004 盖章属于典型废标情形 → LLM 判定涉及
        "rejection_judgments": {"A004#1": True},
        "rejection_reason": "承诺函响应不全与投标函未盖章均触及否决条款",
        "score_items": [{"code": "D001", "name": "业绩得分检查", "full_score": 8, "estimated_score": 5, "note": "缺1项订单"}],
    }
    report = assemble_report(_sample_input(), llm_output)

    assert report["degraded"] is False
    assert report["rejection_risk"]["level"] == "高"
    assert report["rejection_risk"]["reason"] == "承诺函响应不全与投标函未盖章均触及否决条款"

    crit = report["risk_sections"]["critical"]
    a009 = next(e for e in crit if e["rule_doc_code"] == "A009")
    a004 = next(e for e in crit if e["rule_doc_code"] == "A004")
    # A009 规则标记 → rejection_related；A004 走 LLM 判定
    assert a009["rejection_related"] is True and a009["summary"].startswith("集中否决条款")
    assert a004["rejection_related"] is True and a004["summary"] == "投标函未按要求加盖法人章"

    assert report["score_items"] == [
        {"code": "D001", "name": "业绩得分检查", "full_score": 8.0, "estimated_score": 5.0, "note": "缺1项订单"},
    ]


def test_assemble_degrades_when_llm_missing_or_invalid():
    report_input = _sample_input()

    # LLM 整体失败 → 降级，摘要取原文摘录，评级仍按规则（A009 规则标记 → 高）
    degraded = assemble_report(report_input, None, degraded=True)
    assert degraded["degraded"] is True
    assert degraded["rejection_risk"]["level"] == "高"
    a009 = next(e for e in degraded["risk_sections"]["critical"] if e["rule_doc_code"] == "A009")
    assert "承诺函" in a009["summary"]

    # LLM 输出结构不合法（summaries 非法、score_items 幻觉非 D 类）→ 逐项降级
    bad = assemble_report(report_input, {
        "category_summaries": "not-a-dict",
        "score_items": [{"code": "A001", "name": "幻觉项", "full_score": 3, "estimated_score": 1}],
    })
    assert bad["risk_sections"]["critical"][0]["summary"]  # fallback 文本非空
    assert bad["score_items"] == []  # 非 D 类被过滤


def test_assemble_critical_without_rejection_falls_to_medium():
    todos = [_todo("A010 标点检查.md")]
    findings = [_finding("A010 标点检查.md", "标点", "critical", "逗号使用不规范")]
    report = assemble_report(build_report_input(todos, findings), {})
    assert report["rejection_risk"]["level"] == "中"


def test_assemble_rule_based_rejection_codes():
    assert "A009" in REJECTION_RULE_DOC_CODES
    assert "B001" in REJECTION_RULE_DOC_CODES
    assert "C001" in REJECTION_RULE_DOC_CODES


# ---------------------------------------------------------------------------
# 严重段与清单最终等级对齐（38 号复盘 P1-2）
# ---------------------------------------------------------------------------

def _row(rule_code, check_item, key, severity, *, primary=True, title="清单行标题"):
    return {
        "key": key, "rule_code": rule_code, "check_item": check_item, "severity": severity,
        "title": title, "problem": "问题描述", "group_primary": primary,
    }


def test_build_input_takes_group_severity_from_checklist_rows():
    """给了清单行：风险组的等级取该组清单主行里最高的，不再被明细里的等级上调。"""
    todos = [_todo("A009 明确否决条款检查.md"), _todo("A010 标点规范检查.md")]
    findings = [
        # 明细写的是 critical，判定表已把它定成 major
        _finding("A009 明确否决条款检查.md", "否决条款响应", "critical", "承诺函仅响应3/5项"),
        # 这条没有清单行（清单里被滤掉了）→ 仍按明细
        _finding("A010 标点规范检查.md", "标点", "critical", "逗号使用不规范"),
    ]
    rows = [
        _row("A009", "否决条款响应", "A009-01-01", "major"),
        _row("A009", "否决条款响应", "A009-01-02", "minor", title="同项另一条"),
    ]
    report_input = build_report_input(todos, findings, action_items=rows)
    by_code = {c["code"]: c for c in report_input["categories"]}
    a009_groups = by_code["A009"]["risk_groups"]
    assert a009_groups[0]["severity"] == "major"
    # 同一检查项的两行等级不一：主组只带最高等级的那一行，较低等级的行另立一组
    assert a009_groups[0]["issue"] == "清单行标题" and a009_groups[0]["count"] == 1
    assert a009_groups[1]["severity"] == "minor" and a009_groups[1]["issue"] == "同项另一条"
    assert a009_groups[1]["check_item"] == a009_groups[0]["check_item"]
    assert all("split_lower" not in g and "_item_keys" not in g for g in a009_groups)
    assert report_input["item_keys"] == {"A009#1": ["A009-01-01"], "A009#2": ["A009-01-02"]}
    assert by_code["A010"]["risk_groups"][0]["severity"] == "critical"
    assert report_input["item_keys"].get("A010#1", []) == []
    # 分布按"检查项×等级"计（这个检查项在 major、minor 各计 1）；风险项数仍按检查项计
    assert report_input["summary"]["severity_dist"] == {"critical": 1, "major": 1, "minor": 1}
    assert report_input["summary"]["risk_item_count"] == 2


def test_build_input_splits_mixed_check_item_rows_by_level():
    """一个检查项被拆成等级不同的多行（一对多拆分后各按判定表定级）：每个等级一组，
    只收主行；标题照常限条数；风险项数只算检查项."""
    todos = [_todo("B001 资格项检查.md")]
    findings = [_finding("B001 资格项检查.md", "仅文字型信息检查", "critical", "明细说明")]
    rows = (
        [_row("B001", "仅文字型信息检查", "B001-04-01", "minor", title="姓名误填")]
        + [_row("B001", "仅文字型信息检查", f"B001-04-0{i}", "critical", title=f"第{i}条严重问题") for i in (2, 3, 4, 5, 6, 7)]
        + [_row("B001", "仅文字型信息检查", "B001-04-08", "major", title="另一条重要问题")]
        # 同组次要行不参与分组
        + [_row("B001", "仅文字型信息检查", "B001-04-09", "minor", primary=False, title="归并的重复行")]
    )
    report_input = build_report_input(todos, findings, action_items=rows)
    groups = report_input["categories"][0]["risk_groups"]
    assert [(g["id"], g["severity"], g["count"]) for g in groups] == [
        ("B001#1", "critical", 1), ("B001#2", "major", 1), ("B001#3", "minor", 1),
    ]
    assert all(g["check_item"] == "仅文字型信息检查" and g["requirement"] == "招标要求原文" for g in groups)
    assert "等共 6 条" in groups[0]["issue"] and "姓名误填" not in groups[0]["issue"]
    assert groups[2]["issue"] == "姓名误填" and groups[1]["issue"] == "另一条重要问题"
    assert report_input["item_keys"] == {
        "B001#1": [f"B001-04-0{i}" for i in (2, 3, 4, 5, 6, 7)],
        "B001#2": ["B001-04-08"],
        "B001#3": ["B001-04-01"],
    }
    assert report_input["summary"]["severity_dist"] == {"critical": 1, "major": 1, "minor": 1}
    assert report_input["summary"]["risk_item_count"] == 1


def test_assemble_report_lists_each_row_only_in_its_own_section():
    """严重段条目只列与本段等级相同的行：等级混杂的检查项，低等级行出现在同大类对应段的条目里；
    每一行在全部条目里恰好出现一次。"""
    todos = [_todo("B001 资格项检查.md")]
    findings = [_finding("B001 资格项检查.md", "仅文字型信息检查", "critical", "明细说明")]
    rows = [
        _row("B001", "仅文字型信息检查", "B001-04-01", "minor", title="姓名误填"),
        _row("B001", "仅文字型信息检查", "B001-04-02", "critical", title="电话不一致"),
        _row("B001", "仅文字型信息检查", "B001-04-03", "minor", title="页码误填"),
    ]
    report_input = build_report_input(todos, findings, action_items=rows)
    llm_output = {
        "category_summaries": {
            "B001": {"critical": "应答函与基本情况表电话不一致", "minor": "基本情况表技术负责人误填，索引表页码误填"},
        },
        "rejection_judgments": {},
    }
    report = assemble_report(report_input, llm_output, action_items=rows)
    sections = report["risk_sections"]
    assert [e["item_keys"] for e in sections["critical"]] == [["B001-04-02"]]
    assert sections["critical"][0]["action_count"] == 1 and sections["critical"][0]["count"] == 1
    assert sections["critical"][0]["summary"] == "应答函与基本情况表电话不一致"
    assert [e["item_keys"] for e in sections["minor"]] == [["B001-04-01", "B001-04-03"]]
    assert sections["minor"][0]["action_count"] == 2 and sections["minor"][0]["count"] == 1
    assert sections["minor"][0]["summary"] == "基本情况表技术负责人误填，索引表页码误填"
    assert sections["major"] == []
    assert report["summary"]["severity_dist"] == {"critical": 1, "major": 0, "minor": 1}
    assert report["summary"]["risk_item_count"] == 1


def test_assemble_report_moves_rows_lowered_after_input_build():
    """组装输入之后被矛盾调和降了级的行：从原条目里拿出来，在同大类对应段另列一条（原文摘录），
    这一大类各段都不用模型写给原段落的文字；涉废标回填用的行键里不再有它."""
    todos = [_todo("C001 重点项（加星项）检查.md")]
    findings = [
        _finding("C001 重点项（加星项）检查.md", "承诺函", "critical", "明细说明"),
        _finding("C001 重点项（加星项）检查.md", "技术响应", "critical", "明细说明"),
    ]
    rows = [
        _row("C001", "承诺函", "C001-01-01", "critical", title="承诺函落款空白"),
        _row("C001", "承诺函", "C001-01-02", "critical", title="承诺函日期空白"),
        _row("C001", "技术响应", "C001-02-01", "critical", title="星号项未响应"),
    ]
    report_input = build_report_input(todos, findings, action_items=rows)
    llm_output = {"category_summaries": {"C001": {"critical": "模型写的严重段落"}}, "rejection_judgments": {}}
    # 组装输入之后，「承诺函日期空白」被 E001 的印章事实调和成了 minor，另一行没变 → 这个条目等级混杂
    final_rows = [rows[0], dict(rows[1], severity="minor"), rows[2]]
    report = assemble_report(report_input, llm_output, action_items=final_rows)
    sections = report["risk_sections"]
    assert [e["item_keys"] for e in sections["critical"]] == [["C001-01-01", "C001-02-01"]]
    assert sections["critical"][0]["action_count"] == 2 and sections["critical"][0]["count"] == 2
    assert sections["critical"][0]["summary"] == "承诺函落款空白；星号项未响应"
    assert [e["item_keys"] for e in sections["minor"]] == [["C001-01-02"]]
    assert sections["minor"][0]["summary"] == "承诺函日期空白"
    assert report["summary"]["severity_dist"] == {"critical": 2, "major": 0, "minor": 1}


def _random_rows(rng):
    """随机清单行：每个检查项至少一行主行（检查项因为有主行才存在），其余行的主次、等级都随机."""
    rows = []
    for rule in ("A009", "B001", "D001"):
        for item_no in range(1, rng.randint(1, 4)):
            item = f"检查项{rule}{item_no}"
            item_rows = []
            for row_no in range(1, rng.randint(1, 5)):
                item_rows.append(_row(
                    rule, item, f"{rule}-{item_no:02d}-{row_no:02d}",
                    rng.choice(["critical", "major", "minor"]),
                    primary=rng.random() > 0.2,
                    title=f"标题{rule}{item_no}{row_no}",
                ))
            if item_rows and not any(r["group_primary"] for r in item_rows):
                item_rows[0] = dict(item_rows[0], group_primary=True)
            rows.extend(item_rows)
    return rows


def _sections_invariants(report, final_rows, build_rows=None):
    """组装输入时是主行的每一行（final_rows 里按 key 找它的最终等级）恰好出现在一个条目里，
    所在段 = 它的最终等级；条目的 action_count = 它列出的最终主行数."""
    final_by_key = {r["key"]: r for r in final_rows}
    listed = [final_by_key[r["key"]] for r in (build_rows or final_rows) if r["group_primary"]]
    where = {}
    for sev, entries in report["risk_sections"].items():
        for e in entries:
            keys = e.get("item_keys") or []
            assert keys, "条目不能没有行键"
            n_primary = 0
            for k in keys:
                assert k not in where, f"{k} 出现在多个条目里"
                where[k] = sev
                n_primary += bool(final_by_key[k]["group_primary"])
            assert e.get("action_count", 0) == n_primary
    assert set(where) == {r["key"] for r in listed}
    for r in listed:
        assert where[r["key"]] == r["severity"], f"{r['key']} 等级 {r['severity']} 却在 {where[r['key']]} 段"
    dist = report["summary"]["severity_dist"]
    assert dist == {sev: sum(e["count"] for e in report["risk_sections"][sev]) for sev in ("critical", "major", "minor")}


def test_report_sections_stay_aligned_with_rows_on_random_shapes():
    """随机形状：各检查项的行数、等级、主次行都随机。先直接组装；再随机把一部分行降级后组装
    （模拟组装输入之后的矛盾调和）；再随机把一部分行归并成次要行并改等级后组装。
    每一行只出现在与自己最终等级相同的一段，是三种形状下都不变的不变量。"""
    import random

    levels = ("critical", "major", "minor")
    for seed in range(80):
        rng = random.Random(seed)
        todos = [_todo(f"{code} 规则{code}.md") for code in ("A009", "B001", "D001")]
        rows = _random_rows(rng)
        items = sorted({(r["rule_code"], r["check_item"]) for r in rows})
        findings = [
            _finding(f"{code} 规则{code}.md", item, "critical", "明细说明")
            for code, item in items
        ]
        report_input = build_report_input(todos, findings, action_items=rows)
        assert report_input["summary"]["risk_item_count"] == len(items)
        llm_output = {"category_summaries": {}, "rejection_judgments": {}}

        report = assemble_report(report_input, llm_output, action_items=rows)
        _sections_invariants(report, rows)

        rank = {"critical": 3, "major": 2, "minor": 1}
        lowered = [
            dict(r, severity=rng.choice([s for s in levels if rank[s] <= rank[r["severity"]]]))
            if rng.random() < 0.4 else r
            for r in rows
        ]
        report = assemble_report(report_input, llm_output, action_items=lowered)
        _sections_invariants(report, lowered)

        # 真实时序：组装输入时都是主行；之后一部分行归并进了别的组（group_primary=False），等级也可能变了
        all_primary = [dict(r, group_primary=True) for r in rows]
        report_input3 = build_report_input(todos, findings, action_items=all_primary)
        regrouped = [
            dict(r, group_primary=(rng.random() > 0.3), severity=rng.choice(levels))
            for r in all_primary
        ]
        report = assemble_report(report_input3, llm_output, action_items=regrouped)
        _sections_invariants(report, regrouped, build_rows=all_primary)


def test_final_severity_by_group_uses_primary_rows_only():
    assert _final_severity_by_group(
        [{"risk_groups": [{"id": "A010#1"}, {"id": "A010#2"}]}],
        {"A010#1": ["a", "b", "gone"], "A010#2": ["c"]},
        [
            _row("A010", "标点", "a", "minor"),
            _row("A010", "标点", "b", "major", primary=False),   # 同组其余行不参与
            _row("A010", "金额", "c", "weird-level"),              # 未知等级按 major
        ],
    ) == {"A010#1": "minor", "A010#2": "major"}
    assert _final_severity_by_group([{"risk_groups": [{"id": "A010#1"}]}], {"A010#1": ["a"]}, None) == {}


def test_assemble_report_follows_the_final_checklist_severity():
    """条目归哪个严重段以清单行的最终等级为准；组装输入之后又被调和降级的条目跟着挪，
    严重段分布同步重算，摘要不用模型写给原段落的文字。"""
    todos = [_todo("A010 标点规范检查.md")]
    findings = [
        _finding("A010 标点规范检查.md", "标点", "critical", "逗号使用不规范"),
        _finding("A010 标点规范检查.md", "金额", "major", "大小写不一致"),
    ]
    rows = [
        _row("A010", "标点", "A010-01-01", "critical", title="全文逗号误用"),
        _row("A010", "金额", "A010-02-01", "major", title="报价大小写不一致"),
    ]
    report_input = build_report_input(todos, findings, action_items=rows)
    llm_output = {
        "category_summaries": {
            "A010": {"critical": "标点使用不规范", "major": "金额大小写不一致"},
        },
        "rejection_judgments": {},
    }
    before = assemble_report(report_input, llm_output, action_items=rows)
    assert [e["item_keys"] for e in before["risk_sections"]["critical"]] == [["A010-01-01"]]
    assert [e["item_keys"] for e in before["risk_sections"]["major"]] == [["A010-02-01"]]
    assert before["risk_sections"]["major"][0]["summary"] == "金额大小写不一致"
    assert before["summary"]["severity_dist"] == {"critical": 1, "major": 1, "minor": 0}

    # 组装输入之后，矛盾调和把「标点」那行降成了 major
    final_rows = [dict(rows[0], severity="major"), rows[1]]
    report = assemble_report(report_input, llm_output, action_items=final_rows)
    keys = lambda sev: [k for e in report["risk_sections"][sev] for k in e["item_keys"]]  # noqa: E731
    assert keys("critical") == [] and keys("major") == ["A010-01-01", "A010-02-01"]
    assert report["summary"]["severity_dist"] == {"critical": 0, "major": 2, "minor": 0}
    assert report["risk_sections"]["major"][0]["count"] == 2
    assert report["risk_sections"]["major"][0]["summary"] == "全文逗号误用；报价大小写不一致"
    assert report["rejection_risk"]["level"] == "中"


# ---------------------------------------------------------------------------
# _parse_json 容错
# ---------------------------------------------------------------------------

def test_parse_json_plain_and_fenced():
    assert _parse_json('{"a": 1}') == {"a": 1}
    assert _parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert _parse_json('前置说明 {"a": {"b": 2}} 后置') == {"a": {"b": 2}}
    assert _parse_json("不是JSON") is None
    assert _parse_json("[1,2]") is None


# ---------------------------------------------------------------------------
# PDF 导出：总体报告版式 / 旧版式回归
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


def test_pdf_with_overall_report_renders():
    from backend.services.pdf_export import build_review_pdf

    report = assemble_report(_sample_input(), {
        "category_summaries": {"A004": {"critical": "投标函未按要求加盖法人章"}},
        "score_items": [{"code": "D001", "name": "业绩得分检查", "full_score": 8, "estimated_score": 5, "note": "缺1项订单"}],
    })
    pdf_bytes = build_review_pdf(
        "测试项目", None,
        {"category_count": 3, "check_item_count": 3, "risk_item_count": 3},
        _pdf_groups(), overall_report=report,
    )
    assert pdf_bytes[:5] == b"%PDF-"


def test_pdf_without_overall_report_keeps_legacy_layout():
    from backend.services.pdf_export import build_review_pdf

    pdf_bytes = build_review_pdf(
        "测试项目", None,
        {"category_count": 1, "check_item_count": 1, "risk_item_count": 1},
        _pdf_groups(),
    )
    assert pdf_bytes[:5] == b"%PDF-"


def test_pdf_overlong_finding_text_splits_across_pages():
    """单条 finding 的超长字段（>页面高度）不能让导出整体失败（LayoutError 回归）."""
    from backend.services.pdf_export import build_review_pdf

    groups = [{
        "label": "A009 明确否决条款检查",
        "is_compliant": False,
        "non_compliant_count": 1,
        "findings": [{
            "check_item_name": "招标文件否决条款识别与分类",
            "requirement_key": "req_1",
            # 模拟真实事故数据：A009 把整份否决条款清单写进 requirement（2678+ 字）
            "requirement_content": "招标文件中识别的否决条款如下：" + "；".join(
                f"第{i}条 投标人不得存在下列情形之{'一二三四五六七八九十'[i % 10]}，否则投标将被否决" for i in range(200)
            ),
            "bid_content": "已按清单逐项响应" * 50,
            "is_compliant": False,
            "severity": "critical",
            "location_page": None,
            "location_line": None,
            "suggestion": None,
            "explanation": "承诺函仅响应部分否决条款。" * 30,
        }],
    }]
    pdf_bytes = build_review_pdf(
        "超长字段项目", None,
        {"category_count": 1, "check_item_count": 1, "risk_item_count": 1},
        groups,
    )
    assert pdf_bytes[:5] == b"%PDF-"


def test_pdf_overlong_md_table_chunk_renders():
    """md 表格分块（行数少但单元格文本长）超页框不能让导出失败（LayoutError 回归）.

    2026-09-01 生产事故：D001 业绩得分的 bid_content 含 11 行×5 列业绩核对表，
    单元格文本长，_MD_TABLE_CHUNK_ROWS=12 行分块后嵌套表整体 724pt > 页框
    671.8pt，卡片表单行超高无法分页 → LayoutError → 导出 500（用户重试 13 次
    全败）。splitInRow=1 允许行内续排，修复后必须能出 PDF。
    """
    from backend.services.pdf_export import build_review_pdf

    md_rows = [
        "| 序号 | 项目名称（汇总表） | 签订时间 | 合同关键信息（扫描件） | 一致性 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for i in range(1, 11):
        md_rows.append(
            f"| {i} | 某单位{i}号项目后勤服务合同 | 2025-0{i % 9 + 1}-1{i % 9} "
            f"| {'扫描件关键信息逐项核对说明文字很长，' * 8}（详见扫描件） "
            f"| 名称不一致（汇总表缺「技术」二字） |"
        )
    groups = [{
        "label": "D001 业绩得分检查",
        "is_compliant": False,
        "non_compliant_count": 1,
        "findings": [{
            "check_item_name": "评分标准业绩得分规则提取与确认",
            "requirement_key": "req_1",
            "requirement_content": "业绩汇总表与扫描件一致性核对。",
            "bid_content": "经逐项核对业绩汇总表与合同扫描件：\n\n" + "\n".join(md_rows),
            "is_compliant": False,
            "severity": "major",
            "location_page": 3,
            "location_line": None,
            "suggestion": "以扫描件为准更正汇总表。",
            "explanation": "多项业绩的名称/业主与扫描件不一致。",
        }],
    }]
    pdf_bytes = build_review_pdf(
        "md 表格超页项目", None,
        {"category_count": 1, "check_item_count": 1, "risk_item_count": 1},
        groups,
    )
    assert pdf_bytes[:5] == b"%PDF-"


# ---------------------------------------------------------------------------
# PDF 书签目录（outline）：阅读器导航面板按 章节/大类/检查项 跳转
# ---------------------------------------------------------------------------

def _outline_titles(items) -> list[str]:
    """pypdf outline 树（Destination 与子列表混排）展平成标题列表."""
    titles: list[str] = []
    for it in items:
        if isinstance(it, list):
            titles.extend(_outline_titles(it))
        else:
            titles.append(it.title)
    return titles


def test_pdf_contains_outline_bookmarks():
    from pypdf import PdfReader

    from backend.services.pdf_export import build_review_pdf

    report = assemble_report(_sample_input(), {
        "category_summaries": {"A004": "投标函未按要求加盖法人章"},
        "score_items": [{"code": "D001", "name": "业绩得分检查", "full_score": 8, "estimated_score": 5, "note": "缺1项订单"}],
    })
    pdf_bytes = build_review_pdf(
        "测试项目", None,
        {"category_count": 3, "check_item_count": 3, "risk_item_count": 3},
        _pdf_groups(), overall_report=report,
    )
    reader = PdfReader(io.BytesIO(pdf_bytes))
    # 打开即显示目录面板
    assert reader.trailer["/Root"]["/PageMode"] == "/UseOutlines"
    titles = _outline_titles(reader.outline)
    assert "一、严重风险" in titles
    assert "四、评分项得分摘要" in titles
    assert "附录：各大类检查明细" in titles
    assert "A004 投标函检查" in titles
    assert "检查项 1：投标函盖章" in titles


def test_pdf_outline_legacy_layout_categories_top_level():
    """无总体报告的旧版式：大类作为顶级书签，检查项挂在其下."""
    from pypdf import PdfReader

    from backend.services.pdf_export import build_review_pdf

    pdf_bytes = build_review_pdf(
        "测试项目", None,
        {"category_count": 1, "check_item_count": 1, "risk_item_count": 1},
        _pdf_groups(),
    )
    outline = PdfReader(io.BytesIO(pdf_bytes)).outline
    top_titles = [it.title for it in outline if not isinstance(it, list)]
    # 顶级没有"附录"章节，大类直接在第一层
    assert top_titles == ["A004 投标函检查"]
    assert _outline_titles(outline) == ["A004 投标函检查", "检查项 1：投标函盖章"]


# ---------------------------------------------------------------------------
# PDF 明细卡片 Markdown 渲染
# ---------------------------------------------------------------------------

def test_md_inline_converts_tokens():
    from backend.services.pdf_export import _md_inline

    out = _md_inline("**加粗** 与 *斜体* 与 `code` 与 ~~删除~~ 与 [链接](http://x.com)")
    assert "<b>加粗</b>" in out
    assert "<i>斜体</i>" in out
    assert '<font face="Courier">code</font>' in out
    assert "<strike>删除</strike>" in out
    assert "链接（http://x.com）" in out
    # 算式里的星号不应误转斜体
    assert _md_inline("宽度 2*3 与 4*6 相等") == "宽度 2*3 与 4*6 相等"
    # 用户内容先转义，不能注入段落标签
    assert "<script>" not in _md_inline("<script>alert(1)</script>")


def test_md_inline_preserves_blank_fill_lines():
    from backend.services.pdf_export import _md_inline

    # 招标表单原文的空格填写线（4 连以上下划线）不是加粗标记，应原样保留
    assert _md_inline("工期：____，质量要求：____（¥____）") == "工期：____，质量要求：____（¥____）"


def test_md_inline_balances_crossed_markup():
    """md 标记互相跨越时不能产生交叉/未闭合标签（2026-11-16 五虎山导出 500）.

    反引号引用的响应函原文带 ____ 空格线时，__ 加粗会跨越反引号收尾，
    与后插入的 <font> 交叉嵌套，paraparser 抛 ValueError 使整个导出 500。
    """
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph

    from backend.services.pdf_export import CJK_FONT, _ensure_font, _md_inline

    _ensure_font()
    style = ParagraphStyle("probe", fontName=CJK_FONT, fontSize=9, leading=13)
    samples = [
        # 生产真实翻车模式：空格线在反引号引用内，且加粗跨越引用收尾
        "`响应函：____（¥____）的首轮报价，工期：____`；落款：____（签字）",
        "`A **B` C** D",
        "**A ~~B** C~~ D",
        "*A **B* C** D",
        "**未闭合加粗",
    ]
    for s in samples:
        Paragraph(_md_inline(s), style)  # 不应抛 ValueError


def test_pdf_export_survives_straddled_markdown():
    """端到端：含交叉标记/空格填写线的 findings 导出必须成功."""
    from backend.services.pdf_export import build_review_pdf

    groups = [{
        "label": "投标函检查",
        "is_compliant": False,
        "non_compliant_count": 1,
        "findings": [{
            "check_item_name": "投标函检查",
            "requirement_key": "req_1",
            "requirement_content": (
                "1. 第六章“响应文件格式”响应函格式：`（采购人名称）: 愿意以人民币"
                "（大写）____（¥____）的首轮报价，工期：____，质量要求：____`；"
                "落款“供应商：____（盖单位章）／日期”。"
            ),
            "bid_content": None,
            "is_compliant": False,
            "severity": "critical",
            "location_page": None,
            "location_line": None,
            "suggestion": None,
            "explanation": None,
        }],
    }]
    pdf_bytes = build_review_pdf(
        "五虎山", None,
        {"category_count": 1, "check_item_count": 1, "risk_item_count": 1},
        groups,
    )
    assert pdf_bytes[:5] == b"%PDF-"


def test_md_blocks_types():
    from backend.services.pdf_export import _md_blocks

    blocks = _md_blocks(
        "### 标题\n普通段落\n- 无序项\n1. 有序项\n| a | b |\n|---|---|\n| 1 | 2 |"
    )
    kinds = [k for k, _ in blocks]
    assert kinds == ["h", "p", "li", "num", "table"]
    assert blocks[4][1][0] == "| a | b |"


def test_pdf_renders_markdown_findings():
    """明细卡片的 md 字段应按块渲染且导出成功（含嵌套表格与列表）."""
    from pypdf import PdfReader

    from backend.services.pdf_export import build_review_pdf

    md = (
        "招标文件（示例.docx）中识别的否决条款如下：\n"
        "**类型一：集中列出的否决条款（2组）**\n"
        "1. 投标函未加盖公章\n"
        "2. 报价超过最高限价\n"
        "- 另有分散否决要求 3 项\n"
        "| 条款 | 要求 | 响应 |\n|---|---|---|\n| 7.1 | 承诺函 | 未提供 |\n| 7.2 | 证明 | 已提供 |\n"
        + "补充说明段落。" * 300
    )
    groups = [{
        "label": "A009 明确否决条款检查",
        "is_compliant": False,
        "non_compliant_count": 1,
        "findings": [{
            "check_item_name": "招标文件否决条款识别与分类",
            "requirement_key": "req_1",
            "requirement_content": md,
            "bid_content": "- 响应一\n- 响应二",
            "is_compliant": False,
            "severity": "critical",
            "location_page": None,
            "location_line": None,
            "suggestion": "补盖**公章**",
            "explanation": "缺承诺函。",
        }],
    }]
    pdf_bytes = build_review_pdf(
        "md渲染项目", None,
        {"category_count": 1, "check_item_count": 1, "risk_item_count": 1},
        groups,
    )
    assert pdf_bytes[:5] == b"%PDF-"
    text = "".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(pdf_bytes)).pages)
    # 渲染后不应再出现裸 md 标记；文字内容仍在
    assert "**" not in text
    assert "类型一：集中列出的否决条款（2组）" in text
    assert "投标函未加盖公章" in text
    assert "另有分散否决要求 3 项" in text
