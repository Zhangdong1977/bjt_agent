"""代码预检：否决条款穷举扫描、提示词、覆盖核对与兜底明细（2026-12-05 用户反馈 P0-3）.

被测对象是纯函数；夹具是一份按真实招标文件（宣威 2026 热水镇高标准农田，PDF 解析结果）的结构
缩写的招标文件：目录项、章标题、三列 / 四列前附表（含不带的条款号的续行）、冒号结尾的条款与
分行子项、被拆成两行的句子、合同章与投标文件格式章里的干扰句。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.services import review_prechecks as rp
from backend.services.review_consolidation.common import PRECHECK_CHECK_ITEM
from backend.services.review_prechecks import (
    PRECHECK_DOCUMENT,
    PRECHECK_DUPLICATE,
    PRECHECK_FINANCE,
    PRECHECK_NAME_NUMBER,
    PRECHECK_NUMERIC,
    PRECHECK_REJECTION,
    PRECHECK_RESIDUE,
    PRECHECK_UNIT,
    build_prechecks,
    clause_covered,
    fallback_findings,
    precheck_covered,
    prechecks_for_rule,
    render_precheck_section,
    scan_appendix_units,
    scan_duplicate_paragraphs,
    scan_finance_tables,
    scan_name_number,
    scan_numeric_consistency,
    scan_rejection_clauses,
    scan_required_documents,
    scan_template_residue,
    to_precheck,
    uncovered_prechecks,
)

TENDER = """**[第二章 投标人须知 6](#_Toc18862)**
**[第三章 评标办法（综合评估法） 30](#_Toc7128)**

**第一章 招标公告**

2.8 本次招标不接受联合体投标。

**第二章 投标人须知**

投标人须知前附表

| 条款号 | 条 款 名 称 | 编 列 内 容 |
| --- | --- | --- |
| 3.2.2 | 招标控制价 | 注：投标人的投标报价超过总价拦标价的，其投标将被否决。 |
| 3.4.1 | 投标保证金 | ☑要求递交投标保证金 人民币捌万捌仟元整。 |
| 3.6.4 | 电子投标文件格式要求 | 1.投标人应严格按照第七章“投标文件格式”中“技术部分（暗标）编制要求”编制技术部分（暗标）投标文件。否则，评标委员会将否决其投标。 |
| 10.5 | “暗标”评审 | 投标人技术部分附相关照片或图片的，不作为否决投标处理。 |

附件：电子投标文件编制及报送要求

**电子投标文件编制及报送要求**

**4.投标人投标时，须按本附件规定编制及网上递交电子投标文件，如果投标人没有按规定网上递交电子投标文件，视为投标无效。**

1.4.2 投标人不得存在下列情形之一：

（1）为招标人不具有独立法人资格的附属机构（单位）；

（10）被暂停或取消投标资格的；

（13）单位负责人为同一人或者存在控股、管理关系的不同单位，不得参加同一标段投标或者未划分标段的同一招标项目投标。

**1.11分包：**本工程不允许分包。（提供不分包声明书，该声明作为投标文件的组成部分，否则作否决投标处理。）

3.4.2 投标人不按本章第3.4.1项要求提交投标保证金的，其投标文件作无效投标处理。

A3.4 判断投标是否被否决

如技术部分文件未按规定格式填写或出现投标人的名称、标识的，评标委员会可按照少数服从多数的原则否决其投标。

**第三章 评标办法（综合评估法）**

评标办法前附表

| 2.1**初步评审** | | | |
| **条款号** | | **评审因素** | **评审标准** |
| 2.1.1 | 形式评审标准 | 投标人名称 | 与营业执照一致。 |
| 报价唯一 | 只能有一个有效报价。 |
| 2.1.3 | 响应性评审标准 | 投标保证金 | 符合第二章“投标人须知”规定。 |
| 评标澄清、说明或补正 | 不按评标委员会要求进行澄清、说明或补正的作否决投标处理。 |

**注：形式评审、资格评审及响应性评审均为初步评审，其中有一项不满足要求，则不通过**

**初步审查。**

3.评标程序

3.1 初步评审

3.1.1 评标委员会依据本评标办法前附表2.1.1、2.1.2、2.1.3项规定的评审标准对投标文件进行初步评审。有一项不符合评审标准的，作否决投标处理。

3.1.2 投标人有以下情形之一的，其投标作废标处理：

（1）第二章“投标人须知”第1.4.1项规定的任何一种情形的；

（2）串通投标或弄虚作假或有其他违法行为的；

3.1.3 投标报价有算术错误的，评标委员会按以下原则对投标报价进行修正。投标人不接受修正价格的，其投标作废标处理。

（1）投标文件中的大写金额与小写金额不一致的，以大写金额为准；

如评标委员会否决所有投标的，招标人应当依法重新招标。

**第四章 合同条款及格式**

5.4.1监理人有权拒绝承包人提供的不合格材料或工程设备，承包人逾期不更换的，其投标作废标处理。

**第七章 投标文件格式**

二、若我公司有幸中标，贵方可取消我方中标资格，我方承担违约责任。
"""


def _scan(text=TENDER):
    return scan_rejection_clauses(text, source="tender.md")


def _by_no(entries, number):
    return [e for e in entries if e["clause_no"] == number]


# ---------------------------------------------------------------------------
# 识别：条款、表格行、子项、引用展开
# ---------------------------------------------------------------------------

def test_clauses_are_found_in_order_with_chapter_and_flags():
    entries = _scan()
    # 目录项不是章标题：招标公告里的 2.8 仍归第一章
    first = entries[0]
    assert first["clause_no"] == "2.8" and first["chapter"] == "第一章 招标公告"
    assert first["text"] == "本次招标不接受联合体投标。" and first["fallback"] is True
    numbers = [e["clause_no"] for e in entries]
    assert numbers == [
        "2.8", "3.2.2", "3.6.4", "",            # 「4.投标人投标时…」附件里的列表项，无编号
        "1.4.2", "1.11", "3.4.2", "A3.4",       # A3.4：沿用上级条款号
        "2.1.3", "",                            # 前附表续行沿用 2.1.3；「注：…不通过初步审查」无编号
        "3.1.1", "3.1.2", "3.1.3",
    ]


def test_front_table_rows_and_continuation_rows():
    entries = _scan()
    (ctrl_price,) = _by_no(entries, "3.2.2")
    assert ctrl_price["label"] == "招标控制价" and ctrl_price["chapter"] == "第二章 投标人须知"
    assert ctrl_price["section"] == "投标人须知前附表"
    assert "其投标将被否决" in ctrl_price["text"]
    (clarify,) = [e for e in entries if e["label"] == "评标澄清、说明或补正"]
    # 不带条款号的续行归到上面最近的带条款号的行
    assert clarify["clause_no"] == "2.1.3" and clarify["inherited"] is True and clarify["own_no"] == ""
    assert clarify["chapter"] == "第三章 评标办法（综合评估法）"
    # 澄清与否取决于评审过程：列出，但不兜底
    assert clarify["conditional"] is True and clarify["fallback"] is False


def test_consequence_sentence_keeps_the_requirement_before_it():
    (fmt,) = _by_no(_scan(), "3.6.4")
    # 「否则，评标委员会将否决其投标」指代上一句：要求本身要一起带上
    assert fmt["text"].startswith("1.投标人应严格按照第七章")
    assert fmt["text"].endswith("否则，评标委员会将否决其投标。")
    assert fmt["fallback"] is True


def test_colon_ended_clause_collects_sub_items():
    entries = _scan()
    (clause,) = _by_no(entries, "3.1.2")
    assert clause["text"] == "投标人有以下情形之一的，其投标作废标处理："
    assert clause["items"] == [
        "第二章“投标人须知”第1.4.1项规定的任何一种情形的；",
        "串通投标或弄虚作假或有其他违法行为的；",
    ]
    # 引用了 1.4.1，而文档里没有这个条款：只列条款号，不展开
    assert clause["refs"] == ["1.4.1"] and clause["expanded"] == []
    # 「串通投标 / 弄虚作假」只是子项之一：整条不是"有条件"，照常兜底
    assert clause["conditional"] is False and clause["fallback"] is True
    # 3.1.3 以句号结尾：后面的（1）是算术修正规则，不是它的否决子项
    (arith,) = _by_no(entries, "3.1.3")
    assert arith["items"] == [] and "以大写金额为准" not in arith["text"]


def test_disqualifier_list_header_without_the_word_rejection():
    (disq,) = _by_no(_scan(), "1.4.2")
    assert disq["text"] == "投标人不得存在下列情形之一："
    # 正文条款不挂前面附件的小标题
    assert disq["section"] == ""
    # 子项自己带触发词（「取消投标资格」「不得参加…投标」）也归在父条款下，不另立条目
    assert [it[:6] for it in disq["items"]] == ["为招标人不具", "被暂停或取消", "单位负责人为"]
    assert disq["fallback"] is True


def test_unnumbered_paragraph_inherits_nearby_clause_number():
    entries = _scan()
    (dark,) = _by_no(entries, "A3.4")
    assert dark["inherited"] is True and dark["parent"] == "判断投标是否被否决"
    assert "否决其投标" in dark["text"] and dark["fallback"] is True
    # 「A3.4 判断投标是否被否决」是小标题，本身不算条款
    assert not any(e["text"] == "判断投标是否被否决" for e in entries)


def test_sentence_split_across_two_lines_is_joined():
    entries = _scan()
    note = next(e for e in entries if e["clause_no"] == "" and "初步审查" in e["text"])
    assert note["text"].endswith("则不通过初步审查。")
    assert note["section"] == "评标办法前附表"
    # 各章各自编号：第二章的 A3.4 不沿用到第三章
    assert note["inherited"] is False and note["chapter"] == "第三章 评标办法（综合评估法）"
    # 初步评审类别：无编号也可以按类别词核对覆盖，兜底
    assert note["fallback"] is True and "形式评审" in note["match_keys"]


def test_reference_to_front_table_is_expanded():
    (clause,) = _by_no(_scan(), "3.1.1")
    assert clause["text"].startswith("评标委员会依据本评标办法前附表2.1.1、2.1.2、2.1.3项")
    assert clause["refs"] == ["2.1.1", "2.1.2", "2.1.3"]
    expanded = {x["ref"]: x for x in clause["expanded"]}
    # 2.1.2 在文档里没有定义：不展开；2.1.1 的续行（报价唯一）一并带出
    assert set(expanded) == {"2.1.1", "2.1.3"}
    assert expanded["2.1.1"]["title"] == "形式评审标准"
    assert expanded["2.1.1"]["items"] == ["投标人名称：与营业执照一致。", "报价唯一：只能有一个有效报价。"]
    assert expanded["2.1.3"]["items"][0].startswith("投标保证金：")
    assert clause["match_keys"][:4] == ["3.1.1", "2.1.1", "2.1.2", "2.1.3"]


def test_reference_expansion_picks_the_definition_that_matches_the_words():
    text = """**第二章 投标人须知**

2.2.2 招标文件的修改  招标人对招标文件修改的，将同时发布补遗文件。

3.4.1 投标保证金  投标保证金金额：人民币捌万捌仟元整。

3.4.2 投标人不按本章第3.4.1项要求提交投标保证金的，其投标文件作无效投标处理。

**第三章 评标办法**

3.4.1 评标委员会依据本章规定的评审标准评审。
"""
    (bond,) = _by_no(_scan(text), "3.4.2")
    # 3.4.1 在两章里各有一条：取用词重合的那条（投标保证金），不取第三章的评审条款
    assert [x["ref"] for x in bond["expanded"]] == ["3.4.1"]
    assert "捌万捌仟元" in bond["expanded"][0]["items"][0]


# ---------------------------------------------------------------------------
# 排除：否定、否决全部投标、其他主体、合同章、投标人自述
# ---------------------------------------------------------------------------

def test_statements_that_are_not_rejection_conditions_are_excluded():
    entries = _scan()
    texts = " ".join(e["text"] for e in entries) + " ".join(i for e in entries for i in e["items"])
    assert "不作为否决投标处理" not in texts            # 否定：不否决
    assert "否决所有投标" not in texts                  # 否决全部投标
    assert "监理人有权拒绝" not in texts                # 合同条款章：对材料设备，不对投标
    assert "贵方可取消我方中标资格" not in texts        # 投标文件格式里投标人自述的承诺
    assert "要求递交投标保证金 人民币" not in texts      # 只是保证金的定义，被引用时才展开


@pytest.mark.parametrize(
    "sentence, expected",
    [
        ("投标人技术部分附相关照片或图片的，不作为否决投标处理。", False),
        ("除以上暗标编制要求外，其余情况均不作技术标编制不符合“暗标”要求的否决情况理解。", False),
        ("请仔细检查核对，避免因暗标编制不符合要求导致投标被否决。", False),
        ("评标委员会否决所有投标的，招标人应当依法重新招标。", False),
        ("中标人不能按本章第7.3.1项要求提交履约保证金的，视为放弃中标。", False),
        ("投标人依法对评标结果提出异议的，评标委员会应当受理。", False),
        ("A3.4 判断投标是否被否决", False),
        ("在投标有效期内，投标人不得要求撤销或修改其投标文件。", False),
        ("投标人所提交的证明材料真实可查。", False),
        ("逾期送达的投标文件将被拒收。", True),
        ("不通过形式评审的，不得进入下一步评审。", True),
        ("投标报价高于招标控制价的按无效标书处理。", True),
        ("投标人存在下列情形之一的，取消投标资格。", True),
        ("投标截止时间前未完成投标文件传输的，视为撤回投标文件。", True),
        ("投标人提供虚假材料谋取中标的，中标无效。", False),      # 中标无效不是否决条款
    ],
)
def test_single_sentence_trigger_or_not(sentence, expected):
    doc = "**第二章 投标人须知**\n\n1.1 {}\n".format(sentence)
    entries = _scan(doc)
    assert bool(entries) is expected, entries


# ---------------------------------------------------------------------------
# 程序性 / 有条件
# ---------------------------------------------------------------------------

def test_submission_stage_requirements_are_listed_but_never_fallback():
    entries = _scan()
    (submit,) = [e for e in entries if e["clause_no"] == "" and "视为投标无效" in e["text"]]
    assert submit["procedural"] is True and submit["fallback"] is False
    assert submit["section"] == "电子投标文件编制及报送要求"
    # 对投标文件内容的要求照常兜底
    (sub,) = _by_no(entries, "1.11")
    assert "提供不分包声明书" in sub["text"] and sub["procedural"] is False and sub["fallback"] is True


def test_conditional_clauses_are_not_fallbacks():
    text = """**第二章 投标人须知**

3.4.1 投标保证金  ③投标人未被列入严重违法失信名单【提供上述网站查询记录的网页截图及投标人无失信记录的承诺书（若弄虚作假一经核实取消投标资格）】。

3.3.2 出现特殊情况，招标人书面通知延长投标有效期；投标人拒绝延长的，其投标失效。

4.1.1 投标保证金未按要求提交的，其投标文件将被否决。投标截止时间前未上传的，视为撤回投标文件。
"""
    entries = _scan(text)
    (credit,) = _by_no(entries, "3.4.1")
    # 附带提到"弄虚作假"，但它是对投标文件内容的要求（截图 + 承诺书）：可核对
    assert credit["conditional"] is False and credit["fallback"] is True
    (extend,) = _by_no(entries, "3.3.2")
    assert extend["conditional"] is True and extend["fallback"] is False
    (bond,) = _by_no(entries, "4.1.1")
    # 标志只看命中的句子：前一句（保证金）是对内容的要求，后一句（上传）是程序性的
    assert bond["fallback"] is True


def test_chapter_without_headings_is_scanned_as_a_whole():
    entries = _scan("投标人未按要求提交投标保证金的，其投标将被否决。\n\n评标委员会否决所有投标的，招标人应当重新招标。\n")
    assert len(entries) == 1 and entries[0]["chapter"] == "" and entries[0]["fallback"] is False  # 无条款号不兜底


def test_clause_count_is_capped():
    lines = ["**第二章 投标人须知**"] + [
        f"{i}.1 投标人未按要求提交材料 {i} 的，其投标将被否决。" for i in range(1, 60)
    ]
    assert len(_scan("\n\n".join(lines))) == 40


# ---------------------------------------------------------------------------
# 预检条目、规则筛选、读文件
# ---------------------------------------------------------------------------

def test_to_precheck_shape():
    (clause,) = _by_no(_scan(), "3.4.2")
    p = to_precheck(clause)
    assert set(p) == {
        "code", "target_rules", "severity", "title", "detail", "location", "basis", "fix",
        "match_keys", "fallback", "meta",
    }
    assert p["code"] == PRECHECK_REJECTION and p["target_rules"] == ["A009"] and p["severity"] == "major"
    assert p["title"] == "招标文件第 3.4.2 条可能导致否决投标"
    assert p["location"] == "第二章 投标人须知 · 第 3.4.2 条"
    assert "提交投标保证金" in p["basis"] and p["fallback"] is True
    assert p["meta"] is clause
    (clarify,) = [e for e in _scan() if e["label"] == "评标澄清、说明或补正"]
    q = to_precheck(clarify)
    assert q["location"] == "第三章 评标办法（综合评估法） · 评标办法前附表 · 第 2.1.3 条"
    assert q["detail"] == "评标澄清、说明或补正，沿用上级条款号，结果取决于评审过程中的行为"


def test_prechecks_for_rule_filters_by_rule_code():
    prechecks = [to_precheck(e) for e in _scan()]
    other = {"code": "x", "target_rules": ["A012"], "title": "t"}
    assert prechecks_for_rule(prechecks, "A009 明确否决条款检查.md") == prechecks
    assert prechecks_for_rule([*prechecks, other], "docs/rules/A012 承诺与声明检查.md") == [other]
    assert prechecks_for_rule(prechecks, "B001 资格要求检查.md") == []
    assert prechecks_for_rule(None, "A009 x.md") == []


def test_build_prechecks_reads_files_and_filters_by_selected_rules(tmp_path):
    tender = tmp_path / "tender.md"
    tender.write_text(TENDER, encoding="utf-8")
    bid = tmp_path / "bid.md"
    bid.write_text("# 投标文件\n正文", encoding="utf-8")
    missing = tmp_path / "missing.md"

    all_items = build_prechecks([("招标文件.pdf", str(tender)), ("没有解析结果.pdf", str(missing))], [("投标文件.pdf", str(bid))])
    rejections = [p for p in all_items if p["code"] == PRECHECK_REJECTION]
    assert all(p["target_rules"] == ["A009"] for p in rejections)
    assert len(rejections) == len(_scan())                # 读不了的文件只是少它的线索
    assert rejections[0]["meta"]["source"] == "招标文件.pdf"
    # 招标文件要求「提供不分包声明书」，投标文件正文里检索不到 → 另一条线索，投给 A009 / A012
    others = [p for p in all_items if p["code"] != PRECHECK_REJECTION]
    assert [p["code"] for p in others] == [PRECHECK_DOCUMENT] and others[0]["target_rules"] == ["A009", "A012"]
    # 没勾 A009 / A012：一条都不投
    assert build_prechecks([("t", str(tender))], [("b", str(bid))], selected_rules=["B001 资格要求检查.md", "E001 签字盖章检查.md"]) == []
    assert build_prechecks([("t", str(tender))], [("b", str(bid))], selected_rules=["A009 明确否决条款检查.md", "B001 资格要求检查.md"]) != []
    assert build_prechecks([]) == [] and build_prechecks(None) == []


# ---------------------------------------------------------------------------
# 覆盖核对与兜底明细
# ---------------------------------------------------------------------------

def test_clause_covered_by_clause_number_mentions():
    (clause,) = _by_no(_scan(), "3.1.1")
    for report in ("条款 3.1.1：已核对，满足", "招标文件第3.1.1条规定", "第 3. 1. 1 条", "**3.1.1**", "依据前附表 2.1.3 逐项核对"):
        assert clause_covered(clause, report), report
    for report in ("条款 13.1.1", "第 3.1.11 条", "3.1.1.2", "条款 3.1.2：已核对", ""):
        assert not clause_covered(clause, report), report
    # 有条款号但没被提到：两个内容词组同时出现才算
    (bond,) = _by_no(_scan(), "3.4.2")
    assert not clause_covered(bond, "提交投标保证金")
    assert clause_covered(bond, "投标人不按本章第3.4.1项要求提交投标保证金的，其投标文件作无效投标处理")  # 含 3.4.1
    # 无编号的散句：按类别词 / 内容词组
    note = next(e for e in _scan() if e["clause_no"] == "" and "初步审查" in e["text"])
    assert clause_covered(note, "初步评审的形式评审、资格评审、响应性评审均已核对")
    assert not clause_covered(note, "本次审查未发现问题")


def test_uncovered_and_fallback_findings():
    prechecks = [to_precheck(e) for e in _scan()]
    report = "## 检查项4\n条款 3.1.1：已核对，满足。条款 3.1.2：已核对。第 3.4.2 条满足。形式评审 / 资格评审 / 响应性评审均已核对。\n"
    missed = uncovered_prechecks(prechecks, report)
    missed_nos = [p["meta"]["clause_no"] for p in missed]
    # 程序性、有条件的不兜底；报告提到的 / 按类别词覆盖的不再列
    assert "3.1.1" not in missed_nos and "3.1.2" not in missed_nos and "3.4.2" not in missed_nos
    assert not any(p["meta"]["procedural"] or p["meta"]["conditional"] for p in missed)
    assert "2.8" in missed_nos and "1.4.2" in missed_nos and "A3.4" in missed_nos

    rows = fallback_findings(prechecks, report, rule_doc_name="A009 明确否决条款检查.md")
    assert len(rows) == len(missed) == len({r["requirement_key"] for r in rows})
    row = next(r for r in rows if "第 2.8 条" in r["explanation"])
    assert set(row) == {
        "rule_doc_name", "check_item_name", "requirement_key", "requirement_content", "bid_content",
        "is_compliant", "severity", "explanation", "suggestion",
    }
    assert row["rule_doc_name"] == "A009 明确否决条款检查.md"
    assert row["check_item_name"] == PRECHECK_CHECK_ITEM and row["is_compliant"] is False
    assert row["severity"] == "major" and row["bid_content"] is None
    assert row["explanation"] == (
        "第一章 招标公告第 2.8 条规定「本次招标不接受联合体投标。」，AI 审查报告未提及该条款，"
        "投标文件是否满足未经核对。请人工对照原文逐条核对。"
    )
    assert row["requirement_key"] == "precheck_rejection_clause_A009_001"
    assert row["suggestion"].startswith("请对照招标文件原文逐条核对该条款")
    # 全部覆盖：不出兜底行；没有预检：空
    full = "\n".join(p["meta"]["clause_no"] or p["meta"]["text"] for p in prechecks)
    assert fallback_findings(prechecks, full, rule_doc_name="A009 x.md") == []
    assert fallback_findings([], full, rule_doc_name="A009 x.md") == []


def test_fallback_findings_are_capped_and_say_so():
    prechecks = [to_precheck(e) for e in _scan() if e["fallback"]]
    assert len(prechecks) > 3
    rows = fallback_findings(prechecks, "", rule_doc_name="A009 x.md", max_items=3)
    assert len(rows) == 3 and len({r["requirement_key"] for r in rows}) == 3
    assert rows[-1]["explanation"].endswith(f"另有 {len(prechecks) - 3} 处同类条款报告也未提及（已省略）。")


# ---------------------------------------------------------------------------
# 提示词
# ---------------------------------------------------------------------------

def test_render_rejection_section():
    section = render_precheck_section([to_precheck(e) for e in _scan()])
    assert section.startswith("【代码预检提示（程序扫描出的定位线索，未经 AI 核实——请逐条核实，不要照抄结论）】")
    assert "一、可能导致否决 / 废标 / 无效的条款：程序在招标文件里扫到 13 处" in section
    # 逐条：章 · 小节 · 条款号 + 正文 + 子项（程序性的那条不占编号）
    assert "10. 【第三章 评标办法（综合评估法） · 第 3.1.1 条】评标委员会依据本评标办法前附表2.1.1、2.1.2、2.1.3项" in section
    assert "   - 引用 2.1.1（形式评审标准）：" in section
    assert "       · 报价唯一：只能有一个有效报价。" in section
    assert "   - 子项：第二章“投标人须知”第1.4.1项规定的任何一种情形的；" in section
    assert "   - 引用条款 1.4.1（请一并核对）" in section
    # 有条件的条款注明只说明；程序性的只汇总一行
    assert "第 3.1.3 条】" in section and "（结果取决于评审过程中的行为，说明即可）" in section
    assert "另有 1 处属于递交 / 解密 / 开标环节的程序性要求（多数无编号）" in section
    assert "视为投标无效" not in section.split("另有")[0]
    assert "   - 引用 3.4.1（投标保证金）：☑要求递交投标保证金" in section      # 被引用而展开
    # 核对要求
    assert "「条款 3.1.1：已核对，满足 / 不满足（见检查项N）/ 无法确认（原因）」" in section
    assert "程序会按条款号核对报告有没有" in section
    assert section.endswith("\n")


def test_render_other_codes_and_empty():
    assert render_precheck_section([]) == "" and render_precheck_section(None) == ""
    other = {
        "code": "unit_missing", "target_rules": ["A004"], "severity": "major",
        "title": "履约担保金额疑似缺单位", "detail": "写作「8」，招标文件为「合同总价的8%」",
        "location": "投标函附录第 6 行", "basis": "履约担保金额：8", "fallback": True, "meta": {},
    }
    only = render_precheck_section([other])
    assert only.startswith("一、其它定位线索（程序扫描，共 1 条，请逐条核实）：\n")
    assert "1. 履约担保金额疑似缺单位（投标函附录第 6 行）：写作「8」，招标文件为「合同总价的8%」 依据：履约担保金额：8" in only
    both = render_precheck_section([*[to_precheck(e) for e in _scan()], other])
    assert "一、可能导致否决" in both and "二、其它定位线索（程序扫描，共 1 条" in both
    assert "这些线索未经核实：属实的写进对应检查项的不符合项，不属实的不必写。" in both


def test_render_is_bounded_for_long_documents():
    lines = ["**第二章 投标人须知**", "1.1 投标人存在下列情形之一的，其投标将被否决："] + [
        f"（{i}）" + "某项很长的要求说明文字" * 12 + "的；" for i in range(1, 40)
    ]
    prechecks = [to_precheck(e) for e in _scan("\n\n".join(lines))]
    section = render_precheck_section(prechecks)
    assert len(prechecks) == 1 and len(section) < 5000
    (clause,) = prechecks
    assert len(clause["meta"]["items"]) == 16 and all(len(i) <= 221 for i in clause["meta"]["items"])


def test_fallback_rows_are_deduped_across_copies_of_the_same_clause():
    twice = [to_precheck(e, target_rules=("A009",)) for e in _scan()] * 2
    prechecks = [p for p in twice if p["fallback"]]
    rows = fallback_findings(prechecks, "", rule_doc_name="A009 x.md", max_items=99)
    assert len(rows) * 2 == len(prechecks)
    assert len({r["explanation"] for r in rows}) == len(rows)


def test_fallback_rows_keep_findings_that_share_the_same_basis_text():
    """财务表各年度的勾稽线索正文是同一张表（依据相同），缺单位的线索也在同一张表里——说的是三件事，不能并成一条."""
    bid = (
        "（三）财务状况\n\n"
        "| 项目 | 2022年 | 2023年 |\n| --- | --- | --- |\n"
        "| 一、资产总计 | 1000 | 1200 |\n| 流动资产 | 700 | 800 |\n| 固定资产 | 500 | 600 |\n"
        "| 二、负债合计 | 400 | 450 |\n| 三、所有者权益合计 | 600 | 750 |\n"
    )
    prechecks = scan_finance_tables(bid, "")
    assert len(prechecks) == 3 and len({p["basis"] for p in prechecks[:2]}) == 1
    rows = fallback_findings(prechecks, "财务表已核对，无问题。", rule_doc_name="B001 资格项检查.md")
    assert [r["requirement_key"] for r in rows] == [
        "precheck_finance_table_B001_001", "precheck_finance_table_B001_002", "precheck_finance_table_B001_003"]
    assert all(r["check_item_name"] == "预检提示（未经 AI 确认）" and not r["is_compliant"] for r in rows)
    assert [r["explanation"].split("：", 1)[0] for r in rows] == [
        "财务状况表 2022 年度流动资产加固定资产大于总资产", "财务状况表 2023 年度流动资产加固定资产大于总资产", "财务状况表未注明金额单位"]
    # 同一年的同一条线索重复出现（多份投标文件各有一张相同的表）仍然去重
    doubled = fallback_findings(prechecks * 2, "", rule_doc_name="B001 资格项检查.md")
    assert len(doubled) == 3


# ---------------------------------------------------------------------------
# 接线：子代理任务提示词、兜底明细落库
# ---------------------------------------------------------------------------

A009_DOC = "A009 明确否决条款检查.md"
OTHER = {
    "code": "unit_missing", "target_rules": ["A004"], "severity": "major",
    "title": "履约担保金额疑似缺单位", "detail": "写作「8」", "location": "投标函附录第 6 行",
    "basis": "履约担保金额：8", "fallback": True, "meta": {},
}


def test_run_review_puts_only_this_rules_prechecks_into_the_task_prompt(tmp_path):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from mini_agent.schema import Message

    from backend.agent.bid_review_agent import BidReviewAgent

    rule_doc = tmp_path / A009_DOC
    rule_doc.write_text(
        "### 响应文件检查项定义\n#### 检查项1\n##### 检查项名称\n招标文件否决条款识别与分类\n"
        "##### 检查项规则描述\n识别否决条款\n", encoding="utf-8",
    )
    agent = BidReviewAgent(
        project_id="test_project", tender_doc_path="/tmp/test_tender.md", bid_doc_path="/tmp/test_bid.md",
        user_id="test_user", rule_doc_path=str(rule_doc), max_steps=1,
        prechecks=[*[to_precheck(e) for e in _scan()], OTHER],
    )

    async def _noop():
        pass

    agent.initialize = _noop
    seen: list = []

    async def mock_generate(messages=None, **kwargs):
        seen.append([m.content for m in (messages or [])])
        return Message(role="assistant", content="审查完成", thinking=None, tool_calls=[])

    agent.llm_client.generate = mock_generate
    for tool in agent.tools.values():
        tool.execute = AsyncMock(return_value=MagicMock(success=True, content="mocked"))

    try:
        assert asyncio.run(agent.run_review()) == []
    finally:
        asyncio.run(agent.close())

    user_prompt = seen[0][-1]
    assert "【代码预检提示（程序扫描出的定位线索，未经 AI 核实" in user_prompt
    assert "· 第 3.1.1 条】评标委员会依据本评标办法前附表2.1.1、2.1.2、2.1.3项" in user_prompt
    # 不是投给本规则的线索不进提示词
    assert "履约担保金额疑似缺单位" not in user_prompt
    assert "其它定位线索" not in user_prompt
    # 预检段在执行要求之前、检查项清单之后
    assert user_prompt.index("共有 1 个检查项") < user_prompt.index("【代码预检提示") < user_prompt.index("发现即报")


def test_run_review_without_prechecks_has_no_precheck_section(tmp_path):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from mini_agent.schema import Message

    from backend.agent.bid_review_agent import BidReviewAgent

    rule_doc = tmp_path / A009_DOC
    rule_doc.write_text("### 响应文件检查项定义\n#### 检查项1\n##### 检查项名称\n识别\n##### 检查项规则描述\nx\n",
                        encoding="utf-8")
    agent = BidReviewAgent(
        project_id="test_project", tender_doc_path="/tmp/test_tender.md", bid_doc_path="/tmp/test_bid.md",
        user_id="test_user", rule_doc_path=str(rule_doc), max_steps=1,
        prechecks=[OTHER],          # 只有不投给 A009 的线索
    )

    async def _noop():
        pass

    agent.initialize = _noop
    seen: list = []

    async def mock_generate(messages=None, **kwargs):
        seen.append([m.content for m in (messages or [])])
        return Message(role="assistant", content="审查完成", thinking=None, tool_calls=[])

    agent.llm_client.generate = mock_generate
    for tool in agent.tools.values():
        tool.execute = AsyncMock(return_value=MagicMock(success=True, content="mocked"))
    try:
        asyncio.run(agent.run_review())
    finally:
        asyncio.run(agent.close())
    assert "代码预检提示" not in seen[0][-1]


class _Res:
    def __init__(self, many=()):
        self.many = list(many)

    def scalars(self):
        return self

    def all(self):
        return list(self.many)


def _todo(rule_doc_name, status, report_path):
    from types import SimpleNamespace

    return SimpleNamespace(rule_doc_name=rule_doc_name, status=status,
                           result={"report_path": str(report_path)} if report_path else None)


def _emit_with_fake_session(todos, prechecks):
    """_emit_precheck_fallbacks + 替身会话：记录 add_all 的行，不连库；返回 (写入行数, 行)."""
    import asyncio

    from backend.tasks import review_tasks as review_tasks_mod

    added: list = []

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, *args, **kwargs):
            return _Res(todos)

        def add_all(self, rows):
            added.extend(rows)

        async def commit(self):
            pass

    written = asyncio.run(review_tasks_mod._emit_precheck_fallbacks("task-1", prechecks, lambda: _Session()))
    return written, added


A009_REPORT = "## 检查项4：否决条款检查结果汇总输出\n\n条款 3.1.1：已核对，满足。\n"


def test_emit_precheck_fallbacks_writes_uncovered_clauses_for_completed_rules(tmp_path):
    report = tmp_path / "review_task-1_A009 明确否决条款检查.md"
    report.write_text(A009_REPORT, encoding="utf-8")
    prechecks = [to_precheck(e) for e in _scan()] + [OTHER]
    todos = [
        _todo(A009_DOC, "completed", report),
        _todo("A004 投标函检查.md", "completed", tmp_path / "missing.md"),     # 线索不投给 A004：不读报告
        _todo("B001 资格要求检查.md", "failed", None),                        # 整类失败：不出兜底行
    ]
    written, added = _emit_with_fake_session(todos, prechecks)
    expected = uncovered_prechecks([p for p in prechecks if A009_DOC.split(" ")[0] in p["target_rules"]], A009_REPORT)
    assert written == len(added) == len(expected)
    assert all("3.1.1" not in r.explanation.split("规定")[0] for r in added)     # 报告提到的 3.1.1 不再出
    assert {r.rule_doc_name for r in added} == {A009_DOC}
    assert all(r.task_id == "task-1" and r.check_item_name == PRECHECK_CHECK_ITEM for r in added)
    assert all(r.severity == "major" and r.is_compliant is False for r in added)
    assert sorted(r.requirement_key for r in added) == sorted(
        f"precheck_rejection_clause_A009_{i:03d}" for i in range(1, len(added) + 1))
    # 兜底行是"未经核对"的提示，不是判定了不满足
    assert all("未提及该条款" in r.explanation or "未提及该表述" in r.explanation for r in added)
    assert all(r.suggestion.startswith("请对照招标文件原文逐条核对该条款") for r in added)


def test_emit_precheck_fallbacks_skips_failed_or_reportless_rules(tmp_path, caplog):
    import logging

    prechecks = [to_precheck(e) for e in _scan()]
    todos = [
        _todo(A009_DOC, "failed", tmp_path / "report.md"),
        _todo(A009_DOC, "completed", tmp_path / "does-not-exist.md"),          # 没有报告文件
    ]
    with caplog.at_level(logging.INFO, logger="backend.tasks.review_tasks"):
        written, added = _emit_with_fake_session(todos, prechecks)
    assert written == 0 and added == []
    # 一行都没写也要留日志：否则分不清「报告都覆盖到了」和「兜底没跑」
    assert "[Precheck] 0 uncovered precheck hint rows written for task task-1" in caplog.text


def test_emit_precheck_fallbacks_never_raises():
    import asyncio

    from backend.tasks import review_tasks as review_tasks_mod

    def boom():
        raise RuntimeError("db down")

    prechecks = [to_precheck(e) for e in _scan()]
    assert asyncio.run(review_tasks_mod._emit_precheck_fallbacks("t", prechecks, boom)) == 0
    opened: list = []
    assert asyncio.run(review_tasks_mod._emit_precheck_fallbacks("t", [], lambda: opened.append(1))) == 0
    assert asyncio.run(review_tasks_mod._emit_precheck_fallbacks("t", None, boom)) == 0
    assert opened == []


def test_master_agent_and_executor_accept_prechecks():
    from unittest.mock import MagicMock

    from backend.agent.master.master_agent import MasterAgent
    from backend.agent.master.sub_agent_executor import SubAgentExecutor

    prechecks = [to_precheck(e) for e in _scan()]
    master = MasterAgent(
        project_id="p", rule_library_path="rules", tender_docs=[("t", "/t.md")], bid_docs=[("b", "/b.md")],
        user_id="u", prechecks=prechecks,
    )
    assert master.prechecks == prechecks
    executor = SubAgentExecutor(todo_item=MagicMock(), tender_docs=[], bid_docs=[], user_id="u", session_factory=None)
    assert executor.prechecks == []
    assert MasterAgent(project_id="p", rule_library_path="rules", tender_docs=[], bid_docs=[], user_id="u").prechecks == []
