"""Unit tests for E001 signature/seal scope guard across prompt, rules, and consolidation."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.agent.prompt import (
    NO_E001_SCOPE_CONSTRAINT,
    build_system_prompt_with_rule,
)
from backend.services.review_consolidation.pipeline import (
    apply_severity_table,
    filter_non_e001_seal_rows,
    is_pure_seal_signature_row,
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
            "suggestion": "由法定代表人手写签字并加盖单位公章。",
        },
        {
            "key": "r2",
            "rule_code": "A009",
            "title": "响应承诺函遗漏否决条款且未盖章",
            "problem": "第17页承诺函遗漏第3项否决情形未响应，且落款处未加盖单位公章。",
            "suggestion": "补充响应第3项否决情形。",
        },
        {
            "key": "r3",
            "rule_code": "A008",
            "title": "投标总价超最高限价",
            "problem": "报价金额超出招标文件最高限价。",
            "suggestion": "核对并调整报价。",
        },
        {
            "key": "r4",
            "rule_code": "E001",
            "title": "投标函未盖公章",
            "problem": "第4页未检出单位公章。",
            "suggestion": "补盖公章。",
        },
    ]
    assert is_pure_seal_signature_row(rows[0]) is True
    assert is_pure_seal_signature_row(rows[1]) is False
    assert is_pure_seal_signature_row(rows[2]) is False
    assert is_pure_seal_signature_row(rows[3]) is False

    kept, removed = filter_non_e001_seal_rows(rows)
    assert removed == 1
    assert [r["key"] for r in kept] == ["r2", "r3", "r4"]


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
    a001_run = (repo_root / "docs/rules/A001 检查投标文件填写完整性.md").read_text(encoding="utf-8")
    a009_all = (repo_root / "docs/rules-all/A009 明确否决条款检查.md").read_text(encoding="utf-8")

    assert a001_all == a001_run
    assert "法定代表人签字栏空白无任何填写内容" not in a001_all
    assert "检查承诺函是否按要求签署、盖章" not in a009_all
    assert "承诺函未按要求盖章" not in a009_all
