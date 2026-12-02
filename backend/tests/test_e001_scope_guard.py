"""Unit tests for E001 signature/seal scope guard across prompt, rules, and consolidation."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.agent.prompt import (
    NO_E001_SCOPE_CONSTRAINT,
    build_system_prompt_with_rule,
)
from backend.services.review_consolidation.pipeline import (
    ConsolidationContext,
    ConsolidationOptions,
    apply_severity_table,
    filter_non_e001_seal_rows,
    finish,
    is_pure_seal_signature_row,
    log_line,
    run_stage1,
    task_has_e001,
)
from backend.services.review_consolidation.severity_tables import (
    CRITICAL,
    resolve_severity,
)


def test_prompt_injects_scope_constraint_when_e001_not_selected():
    with patch("backend.agent.prompt._is_baidu_image_provider", return_value=True):
        prompt = build_system_prompt_with_rule(
            rule_doc_content="规则正文",
            doc_inventory="文档清单",
            image_directory_map="图片映射",
            seal_enabled=False,
            task_has_e001=False,
        )
    assert NO_E001_SCOPE_CONSTRAINT.strip() in prompt
    assert "【印章检测】" not in prompt


def test_prompt_for_non_e001_rule_when_task_has_e001_omits_seal_section():
    with patch("backend.agent.prompt._is_baidu_image_provider", return_value=True):
        prompt = build_system_prompt_with_rule(
            rule_doc_content="规则正文",
            doc_inventory="文档清单",
            image_directory_map="图片映射",
            seal_enabled=False,
            task_has_e001=True,
        )
    assert NO_E001_SCOPE_CONSTRAINT.strip() not in prompt
    assert "【印章检测】" not in prompt


def test_prompt_for_e001_rule_keeps_seal_section():
    with patch("backend.agent.prompt._is_baidu_image_provider", return_value=True):
        prompt = build_system_prompt_with_rule(
            rule_doc_content="规则正文",
            doc_inventory="文档清单",
            image_directory_map="图片映射",
            seal_enabled=True,
            task_has_e001=True,
        )
    assert NO_E001_SCOPE_CONSTRAINT.strip() not in prompt
    assert "【印章检测】" in prompt


def test_task_has_e001_detection():
    todos_without = [
        SimpleNamespace(rule_doc_path="docs/rules/A001 检查投标文件填写完整性.md"),
        SimpleNamespace(rule_doc_path="docs/rules/A009 明确否决条款检查.md"),
    ]
    todos_with = [
        *todos_without,
        SimpleNamespace(rule_doc_path="docs/rules/E001 签字盖章检查.md"),
    ]
    assert task_has_e001(todos_without, []) is False
    assert task_has_e001(todos_with, []) is True
    assert task_has_e001([], [{"rule_doc_name": "A004 投标函检查.md"}]) is False
    assert task_has_e001([], [{"rule_doc_name": "E001 签字盖章检查.md"}]) is True
    assert task_has_e001([], []) is True


def test_filter_non_e001_seal_rows_filters_pure_and_keeps_substantive():
    rows = [
        {
            "key": "r1",
            "rule_code": "A001",
            "title": "磋商函落款签字栏空白",
            "problem": "第4页磋商函落款处仅有（签字并盖章）模板文字，法定代表人签字与公章均缺失。",
            "fix": "由法定代表人手写签字并加盖单位公章。",
        },
        {
            "key": "r2",
            "rule_code": "A009",
            "title": "响应承诺函遗漏否决条款且未盖章",
            "problem": "第17页承诺函遗漏第3项否决情形未响应，且落款处未加盖单位公章。",
            "fix": "补充响应第3项否决情形。",
        },
        {
            "key": "r3",
            "rule_code": "A008",
            "title": "投标总价超最高限价",
            "problem": "报价金额超出招标文件最高限价。",
            "fix": "核对并调整报价。",
        },
        {
            "key": "r4",
            "rule_code": "E001",
            "title": "投标函未盖公章",
            "problem": "第4页未检出单位公章。",
            "fix": "补盖公章。",
        },
    ]
    assert is_pure_seal_signature_row(rows[0]) is True
    assert is_pure_seal_signature_row(rows[1]) is False
    assert is_pure_seal_signature_row(rows[2]) is False
    assert is_pure_seal_signature_row(rows[3]) is False

    kept, removed = filter_non_e001_seal_rows(rows)
    assert removed == 1
    assert [r["key"] for r in kept] == ["r2", "r3", "r4"]


def test_filter_keeps_production_substantive_regression_samples():
    """36 号文档 2.1 / 2.3 节线上真实误杀样本回归：全部必须保留（绝不误删）."""
    must_keep = [
        # 266a65fd A005 线上实锤误删样本
        {
            "rule_code": "A005",
            "title": "法定代表人姓名栏未录入",
            "problem": "本章节“姓 名”栏未录入法定代表人实际人员名称，仅保留招标文件模板中的“（本人签字）”括号提示文字，属漏填。",
            "fix": "将本章姓名栏替换为法定代表人真实姓名，与营业执照一致后再由本人签字。",
        },
        # d8839689 签署日期超期
        {
            "rule_code": "A005",
            "title": "授权委托书落款日期 2025 年 3 月 25 日超出递交截止时间",
            "problem": "授权委托书签署日期晚于递交截止时间。",
            "fix": "更正签署日期。",
        },
        # B001 响应人名称未填写
        {
            "rule_code": "B001",
            "title": "响应人承诺函响应人名称未填写",
            "problem": "落款栏“响应人（盖章）”处未填写响应人全称。",
            "fix": "补填响应人全称。",
        },
        # d215dc4d 公章对投标专用章授权书残留其他项目招标编号
        {
            "rule_code": "A011",
            "title": "商务文件第 12 章授权书残留其他项目招标编号",
            "problem": "《公章对投标专用章授权书（格式）》中招标编号格式、分段均不符。",
            "fix": "更正为本项目招标编号。",
        },
        # 69160203 投标人栏误填工程名称
        {
            "rule_code": "A001",
            "title": "第一册投标函投标人栏误填工程名称",
            "problem": "“投标人（盖单位公章）”栏误填为工程名称。",
            "fix": "更正为投标人全称。",
        },
        # 8dbcae8a 整表 XXX 且未签章
        {
            "rule_code": "A001",
            "title": "20 号本国产品说明整表数据为 XXX",
            "problem": "表内产品数据全为 XXX，且盖章、公司全称、日期均未填。",
            "fix": "据实填写完整数据。",
        },
        # c3c6aad6 车辆租赁协议零对价 + 车牌号不完全一致 + 未见章面文字
        {
            "rule_code": "B001",
            "title": "车辆租赁协议要素存在瑕疵",
            "problem": "租金 000 元/年零对价、车牌号与行驶证不完全一致，且甲方（盖章）处未见章面文字。",
            "fix": "核实并补充完整协议。",
        },
        # d215dc4d 培训记录单位名称空白 + 未见印章
        {
            "rule_code": "C002",
            "title": "培训记录单位名称空白",
            "problem": "培训记录单位名称空白，“培训单位（盖章）”处未见印章。",
            "fix": "补填单位名称。",
        },
        # e9ca2783 汇总行
        {
            "rule_code": "A009",
            "title": "汇总：19 项条款中 10 项不符合或无法核验",
            "problem": "汇总发现 10 项不符合或无法核验，其中 A6① 属盖章核验。",
            "fix": "逐项核改。",
        },
    ]
    for row in must_keep:
        assert is_pure_seal_signature_row(row) is False, f"unexpectedly filtered: {row['title']}"


def test_filter_catches_clear_pure_seal_rows():
    """典型纯签章行（含报价单/营业执照/业绩合同等文档名）应被正确拦截."""
    must_filter = [
        {
            "rule_code": "A009",
            "title": "响应文件全篇签章缺失",
            "problem": "响应文件各页未加盖单位公章。",
        },
        {
            "rule_code": "D002",
            "title": "第 43、44 页复印件未见投标人公章",
            "problem": "第 43、44 页营业执照复印件未见投标人公章。",
        },
        {
            "rule_code": "B001",
            "title": "业绩合同复印件未加盖响应人公章",
            "problem": "所附业绩合同复印件未加盖响应人公章。",
        },
        {
            "rule_code": "A001",
            "title": "01 号报价明细表法定代表人签字栏空白",
            "problem": "01 号报价明细表落款处法定代表人签字栏空白。",
        },
    ]
    for row in must_filter:
        assert is_pure_seal_signature_row(row) is True, f"expected filtered: {row['title']}"


def test_prompt_vlm_branch_respects_seal_enabled():
    with patch("backend.agent.prompt._is_baidu_image_provider", return_value=False):
        prompt_no_seal = build_system_prompt_with_rule(
            rule_doc_content="规则正文",
            doc_inventory="文档清单",
            image_directory_map="图片映射",
            seal_enabled=False,
            task_has_e001=False,
        )
        prompt_with_seal = build_system_prompt_with_rule(
            rule_doc_content="规则正文",
            doc_inventory="文档清单",
            image_directory_map="图片映射",
            seal_enabled=True,
            task_has_e001=True,
        )
    assert "布局、印章" not in prompt_no_seal
    assert "本规则不执行印章检测" in prompt_no_seal
    assert "布局、印章" in prompt_with_seal


def test_stage1_filter_all_removed_does_not_revive_p0_and_records_stats():
    """未选 E001 且所有行均为纯签章时：stage1 滤空后 finish 不得复活 P0 行，且 stats/log_line 可观测."""
    import asyncio

    todos = [SimpleNamespace(id="t1", rule_doc_name="A001 检查投标文件填写完整性.md", rule_doc_path="docs/rules-all/A001 检查投标文件填写完整性.md", result=None)]
    findings = [
        SimpleNamespace(
            rule_doc_name="A001 检查投标文件填写完整性.md",
            check_item_name="必填项检查",
            severity="major",
            is_compliant=False,
            explanation="第4页投标函未加盖单位公章。",
            suggestion="补盖单位公章。",
            bid_content="",
            tender_requirement="",
            location="",
        )
    ]
    ctx = ConsolidationContext(
        task_id="task-e001-empty",
        todos=todos,
        findings=findings,
        options=ConsolidationOptions(consolidation_enabled=False, grouping_enabled=False, score_table_enabled=False),
    )
    asyncio.run(run_stage1(ctx))
    assert ctx.rows_initialized is True
    assert ctx.rows == []
    assert ctx.stats["e001_filtered"] == 1

    report = {"risk_sections": {"critical": []}, "score_items": []}
    checklist = finish(ctx, report)
    assert checklist["items"] == []
    assert checklist["stats"]["total"] == 0
    assert checklist["stats"]["e001_filtered"] == 1
    assert "e001_filtered=1" in log_line(ctx, checklist)


def test_severity_table_ignores_seal_terms_when_e001_disabled():
    r_enabled = resolve_severity(
        "A009",
        "集中列出否决条款的响应检查",
        "第17页承诺函未按要求盖章",
        ignore_seal_terms=False,
    )
    assert r_enabled["source"] == "table"
    assert r_enabled["level"] == CRITICAL

    r_disabled = resolve_severity(
        "A009",
        "集中列出否决条款的响应检查",
        "第17页承诺函未按要求盖章",
        ignore_seal_terms=True,
    )
    assert r_disabled["source"] == "table_unmatched"

    row = {
        "key": "a009-1",
        "rule_code": "A009",
        "check_item": "集中列出否决条款的响应检查",
        "title": "承诺函未按要求盖章",
        "problem": "第17页承诺函未按要求盖章",
        "severity": "critical",
    }
    apply_severity_table([row], enabled=True, ignore_seal_terms=True)
    assert row["severity_source"] == "table_unmatched"
    assert row["severity"] == "major"


def test_rule_docs_removed_seal_scope_bleed():
    repo_root = Path(__file__).resolve().parents[2]
    a001_all = (repo_root / "docs/rules-all/A001 检查投标文件填写完整性.md").read_text(encoding="utf-8")
    a005_all = (repo_root / "docs/rules-all/A005 法人身份证明检查.md").read_text(encoding="utf-8")
    a009_all = (repo_root / "docs/rules-all/A009 明确否决条款检查.md").read_text(encoding="utf-8")

    a001_run_path = repo_root / "docs/rules/A001 检查投标文件填写完整性.md"
    if a001_run_path.exists():
        assert a001_all == a001_run_path.read_text(encoding="utf-8")
    assert "法定代表人签字栏空白无任何填写内容" not in a001_all
    assert "签署信息" not in a005_all
    assert "检查承诺函是否按要求签署、盖章" not in a009_all
    assert "承诺函未按要求盖章" not in a009_all
