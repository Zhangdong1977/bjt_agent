"""检查范围与要求覆盖对照表（2026-12-05 用户反馈 P1-7）.

被测对象是纯函数；夹具按真实招标文件（宣威 2026 热水镇高标准农田）评标办法前附表的结构缩写：
四列的初步评审表（条款号 | 评审阶段 | 评审因素 | 评审标准，续行不带条款号）、三列的详细评审附表
（条款号与小节名在同一格）。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from backend.services import review_coverage as rc

TENDER = """**第二章 投标人须知**

投标人须知前附表

| 条款号 | 条 款 名 称 | 编 列 内 容 |
| --- | --- | --- |
| 1.4.1 | 投标人资质条件、能力和信誉 | 1.营业执照：同招标公告内容； 2.资质要求：同招标公告内容； |

**第三章 评标办法（综合评估法）**

**评标办法前附表**

|  |  |  |  |
| --- | --- | --- | --- |
| 2.1**初步评审** | | | |
| **条款号** | | **评审因素** | **评审标准** |
| 2.1.1 | 形式评审标准 | 投标人名称 | 与营业执照、资质证书、安全生产许可证一致。 |
| 投标文件的电子签章 | 符合第二章“投标人须知”规定。 |
| 授权委托书 | 符合第七章“投标文件格式”要求 |
| 报价唯一 | 只能有一个有效报价。 |
| 2.1.2 | 资格评审标准 | 营业执照 | 具备有效的营业执照。 |
| 施工组织措施 （15分） | （1）施工组织措施有力且满足招标文件要求的得12—15分；如工期紧张… |

**详细评审附表**

|  |  |  |
| --- | --- | --- |
| 2.2**详细评审** | | |
| **条款号** | **评分因素** | **评分标准** |
| 2.2.1 | 分值构成  （总分100分） | **技术部分：65分**  **商务部分：35分** |
| 2.2.3  **商务部分评分标准**  **（35分）** | 投标总报价  （30分） | 本工程设置招标控制价，投标报价高于招标控制价的按无效标书处理。 |
| 项目管理人员配置  （5分） | （1）岗位责任制度健全，拟投入项目机构人员配置超过招标文件最低要求… |
"""


def _requirements(text=TENDER):
    return rc.extract_requirements(text)


# ---------------------------------------------------------------------------
# 评标办法前附表 → 评审因素
# ---------------------------------------------------------------------------

def test_extract_requirements_from_evaluation_tables():
    reqs = _requirements()
    assert [(r["no"], r["stage"], r["factor"]) for r in reqs] == [
        ("2.1.1", "形式评审标准", "投标人名称"),
        ("2.1.1", "形式评审标准", "投标文件的电子签章"),       # 续行沿用上一行的条款号与阶段
        ("2.1.1", "形式评审标准", "授权委托书"),
        ("2.1.1", "形式评审标准", "报价唯一"),
        ("2.1.2", "资格评审标准", "营业执照"),
        ("2.1.2", "资格评审标准", "施工组织措施 （15分）"),
        ("2.2.3", "商务部分评分标准", "投标总报价 （30分）"),    # 条款号后面的小节名 + 评分因素
        ("2.2.3", "商务部分评分标准", "项目管理人员配置 （5分）"),
    ]
    assert reqs[0]["standard"] == "与营业执照、资质证书、安全生产许可证一致。" and reqs[0]["line"] == 17
    assert reqs[6]["standard"] == "（35分） 本工程设置招标控制价，投标报价高于招标控制价的按无效标书处理。"
    # 「分值构成」不是对投标文件的要求；投标人须知前附表（没有评审因素表头）不取；分组标题行不取
    assert not any("分值构成" in r["factor"] or "初步评审" in r["factor"] or "资质条件" in r["factor"] for r in reqs)


def test_extract_requirements_handles_noise_and_empty_input():
    noisy = "\n".join([
        "| 条款号 | 评审因素 | 评审标准 |",
        "| --- | --- | --- |",
        "| 10.5% | 评标委员会 | 按评审标准 |",          # 百分数不是条款号，按续行处理
        "| **条款号** | **评审因素** | **评审标准** |",   # 表格里再出现一遍表头
        "| 2.1 | 投标报价 | 低于控制价 |",
        "| 1.浮动值计算公式：Y=100×（投标人报价—评标基准价）/评标基准价 | |",   # 整行备注：只有一格有内容
        "| **暗标编制要求：** 暗标的编制要求：一、技术标暗标文件… | |",
    ])
    assert [r["factor"] for r in _requirements(noisy)] == ["评标委员会", "投标报价"]
    assert _requirements("") == [] and _requirements(None) == []
    assert rc.extract_requirements("没有表格的招标文件\n\n| 条款号 | 条款名称 | 内容 |\n| --- | --- | --- |") == []


def test_rules_for_factor_and_standard():
    assert rc.rules_for("投标文件的电子签章", "符合第二章“投标人须知”规定。") == (["E001"], ["电子签章"])
    assert rc.rules_for("授权委托书", "符合第七章“投标文件格式”要求") == (
        ["A006", "E001", "A001", "A002", "A009"], ["授权委托", "投标文件格式"],
    )
    assert rc.rules_for("投标总报价 （30分）", "") == (["A004", "A008", "A009"], ["投标总报价"])
    # 评分项只看名字：评分标准正文里举的例子（「如工期紧张」）不算
    assert rc.rules_for("施工组织措施 （15分）", "（1）施工组织措施有力的得12—15分；如工期紧张…") == ([], [])
    assert rc.rules_for("工期", "符合第二章规定。") == (["A003", "A004"], ["工期"])


# ---------------------------------------------------------------------------
# 对照
# ---------------------------------------------------------------------------

def _row(key, rule, title, *, severity="major", **kw):
    row = {
        "key": key, "rule_code": rule, "severity": severity, "title": title, "problem": "", "basis": "",
        "source_quote": "", "check_item": "",
    }
    row.update(kw)
    return row


ROWS = [
    _row("A004-03-01", "A004", "投标报价高于招标控制价", severity="critical", problem="投标报价 9,000,000 元"),
    _row("A008-01-01", "A008", "投标报价检查未发现不符合项", severity="minor", problem="报价唯一",
         severity_source="compliant_statement"),
    _row("B001-02-01", "B001", "仅需图片型证明材料检查未发现不符合项", severity="minor",
         problem="营业执照、资质证书均已提供", severity_source="compliant_statement"),
    _row("E001-01-01", "E001", "投标文件首页电子签章疑似缺失", hint="observation"),     # 提示行不参与对照
    _row("A004-01-02", "A004", "投标函附录工期只写了数", severity="major", problem="工期 120 没写单位"),
]


def _coverage(pairs, rows=ROWS, status=None):
    status = {"A004": "completed", "A008": "completed", "B001": "completed", "A012": "failed"} if status is None else status
    requirements = [{"no": "2.1.1", "stage": "", "factor": factor, "standard": standard, "line": 1}
                    for factor, standard in pairs]
    return rc.build_coverage(requirements, rows, status)


def test_coverage_status_by_matched_rows():
    (price,) = _coverage([("投标报价", "")])["items"]
    assert price["status"] == "issue" and price["basis"] == "row"
    assert price["issue_count"] == 1 and price["max_severity"] == "critical" and price["row_keys"] == ["A004-03-01"]
    assert price["checked_by"] == ["A004", "A008"] and price["rules"] == ["A004", "A008", "A009"]
    assert price["unselected"] == ["A009"]                                  # 负责的规则里没勾选的
    # 对上的都是"已核对、无问题"的陈述
    (license_row,) = _coverage([("营业执照", "具备有效的营业执照。")])["items"]
    assert license_row["status"] == "ok" and license_row["basis"] == "row"
    assert license_row["checked_by"] == ["B001"] and license_row["row_keys"] == ["B001-02-01"]
    # 同一事项两条不同等级的问题：取最高
    both = _coverage([("投标报价", "")], rows=[ROWS[0], _row("A008-02-01", "A008", "投标报价大小写不一致")])["items"][0]
    assert both["issue_count"] == 2 and both["max_severity"] == "critical"
    assert both["row_keys"] == ["A004-03-01", "A008-02-01"]
    # 负责的规则查完了、清单里没有对得上的记录：按规则整体算查过
    (quality,) = _coverage([("质量承诺", "")])["items"]
    assert quality["status"] == "ok" and quality["basis"] == "rule" and quality["row_keys"] == []
    (duration,) = _coverage([("工期", "")])["items"]
    assert duration["status"] == "issue" and duration["issue_count"] == 1 and duration["max_severity"] == "major"


def test_coverage_counts_a_row_once_however_many_keywords_it_hits():
    """一条要求的关键词「财务」「类似项目」都写在同一清单行里：只算一条、键只列一次."""
    row = _row("B001-05-01", "B001", "财务状况表营业收入与业绩表不一致", problem="营业收入与业绩表对不上")
    (item,) = _coverage([("资质及财务状况", "提供经审计的财务报告；有类似项目业绩的得满分")], rows=[row],
                        status={"B001": "completed", "D001": "completed", "D002": "completed"})["items"]
    assert item["status"] == "issue" and item["issue_count"] == 1
    assert item["row_keys"] == ["B001-05-01"] and item["checked_by"] == ["B001"]
    assert rc.status_label(item) == "有问题 1 条（最高 重要）"
    # 合规陈述行命中两个关键词：同样只列一次
    (ok,) = _coverage([("资质及财务状况", "提供经审计的财务报告；有类似项目业绩的得满分")],
                      rows=[_row("B001-05-01", "B001", "财务报告已提供，业绩满足要求", severity_source="compliant_statement")],
                      status={"B001": "completed", "D001": "completed", "D002": "completed"})["items"]
    assert ok["status"] == "ok" and ok["row_keys"] == ["B001-05-01"]


def test_coverage_unchecked_reasons():
    items = _coverage([("投标文件的电子签章", ""), ("施工组织措施 （15分）", ""), ("廉洁自律", ""), ("信誉要求", "")])["items"]
    seal, technical, integrity, credit = items
    assert seal["status"] == "unchecked" and seal["reason"] == "unselected"      # 提示行不算，E001 也没勾选
    assert technical["status"] == "unchecked" and technical["reason"] == "no_rule"
    assert integrity["status"] == "unchecked" and integrity["reason"] == "failed"
    # 负责的两条规则里有一条查完了：算查过
    assert credit["status"] == "ok" and credit["basis"] == "rule"
    running = _coverage([("廉洁自律", "")], status={"A012": "running"})["items"][0]
    assert running["status"] == "unchecked" and running["reason"] == "unfinished"
    cov = rc.build_coverage([], [], {})
    assert cov["summary"] == {"total": 0, "issue": 0, "ok": 0, "unchecked": 0, "unselected": 0, "no_rule": 0, "failed": 0}
    assert cov["note"] == rc.NOTE


def test_coverage_summary():
    cov = _coverage([("投标报价", ""), ("营业执照", ""), ("工期", ""), ("质量承诺", ""), ("施工组织措施 （15分）", ""),
                     ("廉洁自律", ""), ("投标文件的电子签章", "")])
    assert cov["summary"] == {
        "total": 7, "issue": 2, "ok": 2, "unchecked": 3, "unselected": 1, "no_rule": 1, "failed": 1,
    }
    assert cov["source"] == "评标办法前附表"


# ---------------------------------------------------------------------------
# 检查范围 + 入口
# ---------------------------------------------------------------------------

def _todo(name, status="completed"):
    return SimpleNamespace(rule_doc_name=name, status=status)


def _make_library(root: Path, *names: str) -> Path:
    lib = root / "rules"
    lib.mkdir()
    for name in names:
        (lib / name).write_text("x", encoding="utf-8")
    return lib


def test_scope_lists_unselected_rules_from_the_library(tmp_path):
    lib = _make_library(tmp_path, "A004 投标函检查.md", "B001 资格项检查.md", "E001 签字盖章检查.md")
    (lib / "notes.txt").write_text("不是规则", encoding="utf-8")
    todos = [_todo("A004 投标函检查.md"), _todo("B001 资格项检查.md", "failed"), _todo("A004 投标函检查.md")]
    scope = rc.build_scope(todos, lib)
    assert scope == {
        "selected_rules": [{"code": "A004", "name": "A004 投标函检查"}, {"code": "B001", "name": "B001 资格项检查"}],
        "unselected_rules": [{"code": "E001", "name": "E001 签字盖章检查"}],
        "total_rules": 3,
    }
    assert rc.rule_status_of(todos) == {"A004": "completed", "B001": "failed"}
    # dict 形态的 todo 也行；列不出规则库目录（本地开发、路径不对）时只报勾选的
    assert rc.build_scope([{"rule_doc_name": "A004 投标函检查.md", "status": "completed"}], lib)["selected_rules"] == [
        {"code": "A004", "name": "A004 投标函检查"},
    ]
    missing = rc.build_scope(todos, tmp_path / "nope")
    assert missing["unselected_rules"] == [] and missing["total_rules"] == 2
    assert rc.build_scope([], None) == {"selected_rules": [], "unselected_rules": [], "total_rules": 0}
    assert rc.list_rule_docs(None) == [] and rc.list_rule_docs(tmp_path / "nope") == []


def test_scope_and_coverage_reads_tender_docs(tmp_path):
    tender = tmp_path / "tender.md"
    tender.write_text(TENDER, encoding="utf-8")
    todos = [_todo("A004 投标函检查.md"), _todo("A008 投标报价检查.md")]
    scope, coverage = rc.build_scope_and_coverage(
        todos, ROWS, [("d1", "招标文件.pdf", str(tender)), ("d2", "没有解析结果.pdf", str(tmp_path / "missing.md"))],
        tmp_path / "nope",
    )
    assert [r["code"] for r in scope["selected_rules"]] == ["A004", "A008"]
    assert coverage["summary"]["total"] == 8
    by_factor = {it["factor"]: it for it in coverage["items"]}
    assert by_factor["投标文件的电子签章"]["reason"] == "unselected"
    assert by_factor["投标总报价 （30分）"]["status"] == "issue" and by_factor["投标总报价 （30分）"]["checked_by"] == ["A004", "A008"]
    # 招标文件里没有评审因素表 / 读不了：不出对照表
    (tender2 := tmp_path / "t2.md").write_text("没有评审因素表的招标文件", encoding="utf-8")
    scope, coverage = rc.build_scope_and_coverage(todos, ROWS, [("d", "t.pdf", str(tender2))], None)
    assert coverage is None and scope["selected_rules"][0]["code"] == "A004"
    assert rc.build_scope_and_coverage([], [], [("d", "t.pdf", str(tmp_path / "missing.md"))], None)[1] is None


# ---------------------------------------------------------------------------
# 编排：generate_overall_report 把两块挂到报告上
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
    async def generate(self, messages=None, **kwargs):
        return SimpleNamespace(
            content='{"category_summaries": {"A004": {"critical": "报价超限"}}, "rejection_judgments": {}, '
                    '"rejection_reason": "报价超控制价", "score_items": []}',
            usage=None,
        )


def _scripts(todos, findings, tender_path):
    """generate_overall_report 里的查询顺序：task, project, todos, findings, tender_docs, 投标页数, user, agent_steps."""
    return [
        _Res(one=SimpleNamespace(id="t1", project_id="p1")),
        _Res(one=SimpleNamespace(id="p1", user_id="u1")),
        _Res(many=todos),
        _Res(many=findings),
        _Res(many=[SimpleNamespace(id="d1", original_filename="招标文件.pdf", parsed_markdown_path=tender_path)]),
        _Res(many=[]),
        _Res(one=SimpleNamespace(id="u1", external_user_id=7, username="tester", enterprise_name="测试企业",
                                 interior_user=False)),
        _Res(many=[]),
    ]


def test_generate_overall_report_attaches_scope_and_coverage(monkeypatch, tmp_path):
    from backend import config as config_mod
    from backend.agent import report_agent
    from backend.services.review_consolidation import pipeline as pipeline_mod
    from backend.services.review_consolidation.pipeline import ConsolidationOptions

    monkeypatch.setattr(pipeline_mod, "options_from_settings",
                        lambda: ConsolidationOptions(consolidation_enabled=False, grouping_enabled=False, score_table_enabled=False))
    lib = _make_library(tmp_path, "A004 投标函检查.md", "E001 签字盖章检查.md")
    tender = tmp_path / "tender.md"
    tender.write_text(TENDER, encoding="utf-8")
    monkeypatch.setattr(config_mod, "get_settings", lambda: SimpleNamespace(rule_library_path=lib))
    todos = [SimpleNamespace(rule_doc_name="A004 投标函检查.md", status="completed", result={})]
    findings = [{
        "id": "f1", "rule_doc_name": "A004 投标函检查.md", "check_item_name": "投标函检查", "requirement_key": "req_001",
        "requirement_content": "招标要求原文", "bid_content": "投标内容", "is_compliant": False, "severity": "critical",
        "explanation": "投标报价高于招标控制价", "suggestion": "调整报价", "location_page": None,
    }]
    report = asyncio.run(report_agent.generate_overall_report(
        "t1", lambda: _FakeSession(_scripts(todos, findings, str(tender))), llm_client=_Client(), meter_usage=False,
    ))
    assert report is not None
    assert report["scope"] == {
        "selected_rules": [{"code": "A004", "name": "A004 投标函检查"}],
        "unselected_rules": [{"code": "E001", "name": "E001 签字盖章检查"}],
        "total_rules": 2,
    }
    coverage = report["requirement_coverage"]
    by_factor = {it["factor"]: it for it in coverage["items"]}
    # 清单里那条 critical 对到了「报价唯一」；签章因为没勾选 E001 没人看；技术评分项没有对应规则
    assert by_factor["报价唯一"]["status"] == "issue" and by_factor["报价唯一"]["row_keys"] == [
        r["key"] for r in report["action_checklist"]["items"]
    ]
    assert by_factor["投标文件的电子签章"]["reason"] == "unselected"
    assert by_factor["施工组织措施 （15分）"]["reason"] == "no_rule"
    assert coverage["summary"]["total"] == 8


def test_generate_overall_report_survives_coverage_failure(monkeypatch, tmp_path):
    from backend import config as config_mod
    from backend.agent import report_agent
    from backend.services.review_consolidation import pipeline as pipeline_mod
    from backend.services.review_consolidation.pipeline import ConsolidationOptions

    monkeypatch.setattr(pipeline_mod, "options_from_settings",
                        lambda: ConsolidationOptions(consolidation_enabled=False, grouping_enabled=False, score_table_enabled=False))

    def boom(*args, **kwargs):
        raise RuntimeError("settings exploded")

    monkeypatch.setattr(config_mod, "get_settings", boom)
    todos = [SimpleNamespace(rule_doc_name="A004 投标函检查.md", status="completed", result={})]
    report = asyncio.run(report_agent.generate_overall_report(
        "t1", lambda: _FakeSession(_scripts(todos, [], str(tmp_path / "missing.md"))), llm_client=_Client(), meter_usage=False,
    ))
    assert report is not None and "scope" not in report and "requirement_coverage" not in report


# ---------------------------------------------------------------------------
# 显示文字 + PDF
# ---------------------------------------------------------------------------

def test_status_label_wording():
    issue, ok_row, technical, seal = _coverage(
        [("投标报价", ""), ("营业执照", "具备有效的营业执照。"), ("施工组织措施 （15分）", ""), ("投标文件的电子签章", "")]
    )["items"]
    assert rc.status_label(issue) == "有问题 1 条（最高 严重）"
    assert rc.status_label(ok_row) == "已核对，未报问题"
    assert rc.status_label(_coverage([("质量承诺", "")])["items"][0]) == "规则已查，未报问题"
    assert rc.status_label(technical) == "无对应检查规则"
    assert rc.status_label(seal) == "未检查：规则未勾选"
    assert rc.status_label(_coverage([("廉洁自律", "")])["items"][0]) == "未检查：规则未查成"
    assert rc.status_label({"status": "issue", "issue_count": 3}) == "有问题 3 条"
    assert rc.status_label({"status": "unchecked", "reason": "whatever"}) == "未检查"
    assert rc.status_label({"status": "unchecked"}) == "未检查"


def _pdf_reader(pdf_bytes):
    import io

    from pypdf import PdfReader

    return PdfReader(io.BytesIO(pdf_bytes))


def _pdf_titles(pdf_bytes) -> list[str]:
    titles: list[str] = []

    def walk(items):
        for it in items:
            if isinstance(it, list):
                walk(it)
            else:
                titles.append(it.title)

    walk(_pdf_reader(pdf_bytes).outline)
    return titles


def _pdf_body(pdf_bytes) -> str:
    return "".join("".join((p.extract_text() or "").split()) for p in _pdf_reader(pdf_bytes).pages)


def _overall(coverage, scope):
    return {
        "schema_version": 2, "generated_at": "2026-12-05T00:00:00+00:00", "degraded": False,
        "summary": {"category_count": 3, "check_item_count": 3, "risk_item_count": 3,
                    "severity_dist": {"critical": 1, "major": 0, "minor": 0}, "failed_categories": []},
        "rejection_risk": {"level": "高", "reason": "投标报价高于招标控制价"},
        "risk_sections": {"critical": [], "major": [], "minor": []},
        "score_items": [{"code": "D001", "name": "业绩得分检查", "full_score": 8.0, "estimated_score": 5.0,
                         "note": "缺 1 项"}],
        "scope": scope, "requirement_coverage": coverage,
    }


def test_pdf_coverage_chapter_and_scope_note():
    from backend.services.pdf_export import build_review_pdf

    coverage = _coverage([("投标报价", ""), ("营业执照", "具备有效的营业执照。"),
                          ("施工组织措施 （15分）", ""), ("投标文件的电子签章", "")])
    scope = {
        "selected_rules": [{"code": "A004", "name": "A004 投标函检查"}, {"code": "A008", "name": "A008 投标报价检查"},
                           {"code": "B001", "name": "B001 资格项检查"}, {"code": "A012", "name": "A012 承诺与声明专项检查"}],
        "unselected_rules": [{"code": "E001", "name": "E001 签字盖章检查"},
                             {"code": "A013", "name": "A013 语言与逻辑检查"}],
        "total_rules": 6,
    }
    pdf_bytes = build_review_pdf(
        "对照项目", None,
        {"category_count": 3, "check_item_count": 3, "risk_item_count": 3},
        [], overall_report=_overall(coverage, scope),
    )
    assert pdf_bytes[:5] == b"%PDF-"
    titles = _pdf_titles(pdf_bytes)
    assert titles[:4] == ["一、严重风险", "二、重要风险", "三、一般风险", "四、要求覆盖对照表"]
    assert "五、评分项得分摘要" in titles and "四、评分项得分摘要" not in titles      # 后面的章顺延
    body = _pdf_body(pdf_bytes)
    # 检查范围提示 + 对照表摘要 + 四种核对情况 + 没勾选的规则在"负责规则"里标出来
    assert "检查范围：本次勾选4条规则，未勾选2条" in body and "E001签字盖章检查" in body
    assert "共4条评审因素：有问题1条，未报问题1条，未检查2条" in body
    assert "规则未勾选1" in body and "没有对应的检查规则1" in body
    for label in ("有问题1条（最高严重）", "已核对，未报问题", "无对应检查规则", "未检查：规则未勾选"):
        assert label in body, label
    assert "负责规则" in body and "核对情况" in body and "施工组织措施" in body
    assert body.count("（未勾选）") >= 2                                   # E001、A009、A005、A011


def test_pdf_without_coverage_keeps_chapter_numbers():
    """没有对照表（招标文件里没有评审因素表 / 旧任务）时版式不变；只有未勾选提示也能出."""
    from backend.services.pdf_export import build_review_pdf

    overall = _overall(None, {
        "selected_rules": [{"code": "A004", "name": "A004 投标函检查"}],
        "unselected_rules": [{"code": "E001", "name": "E001 签字盖章检查"}], "total_rules": 2,
    })
    pdf_bytes = build_review_pdf(
        "旧任务", None, {"category_count": 1, "check_item_count": 1, "risk_item_count": 1}, [], overall_report=overall,
    )
    titles = _pdf_titles(pdf_bytes)
    assert "四、评分项得分摘要" in titles and not any("要求覆盖对照表" in t for t in titles)
    body = _pdf_body(pdf_bytes)
    assert "未勾选1条" in body and "要求覆盖对照表" not in body
    # 全勾选：不出检查范围提示
    overall["scope"] = {"selected_rules": [{"code": "A004", "name": "A004 投标函检查"}], "unselected_rules": [], "total_rules": 1}
    assert "检查范围" not in _pdf_body(build_review_pdf(
        "全勾选", None, {"category_count": 1, "check_item_count": 1, "risk_item_count": 1}, [], overall_report=overall,
    ))
