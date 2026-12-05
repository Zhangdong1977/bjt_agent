"""代码预检 · 关键数值机检（2026-12-05 用户反馈 P2-8）.

财务状况表勾稽、投标函附录缺单位的数值、同一事项多处取值不一致、招标文件要求提供的声明检索不到、
项目名称 / 编号、模板残留、近似重复段落；以及它们的覆盖核对、兜底明细和入口编排。
夹具按真实投标文件（宣威 2026 热水镇高标准农田）解析结果的结构缩写。
"""

from __future__ import annotations

import pytest

from backend.services import review_prechecks as rp
from backend.services.review_consolidation.common import PRECHECK_CHECK_ITEM
from backend.services.review_prechecks import (
    PRECHECK_DOCUMENT,
    PRECHECK_DUPLICATE,
    PRECHECK_FINANCE,
    PRECHECK_NAME_NUMBER,
    PRECHECK_NUMERIC,
    PRECHECK_RESIDUE,
    PRECHECK_UNIT,
    build_prechecks,
    fallback_findings,
    precheck_covered,
    scan_appendix_units,
    scan_duplicate_paragraphs,
    scan_finance_tables,
    scan_name_number,
    scan_numeric_consistency,
    scan_required_documents,
    scan_template_residue,
    uncovered_prechecks,
)

FINANCE_BID = """二、2023年至2025年的财务情况

|  |  |  |  |  |
| --- | --- | --- | --- | --- |
| 项目或指标 | 单位 | 2023年 | 2024年 | 2025年 |
| 一、注册资金 | 万元 | 3006 | 3006 | 3006 |
| 二、净资产 | 万元 | 664.23 | 809.92 | 887.45 |
| 三、总资产 | 万元 | 1083.78 | 1206.62 | 1714.06 |
| 四、固定资产 | 万元 | 34.53 | 95.81 | 52.53 |
| 五、流动资产 | 万元 | 1059.95 | 1136.52 | 1661.40 |
| 六、流动负债 | 万元 | 419.55 | 396.70 | 826.61 |
| 七、负债合计 | 万元 | 419.55 | 396.70 | 826.61 |
"""
FINANCE_TENDER = "3.8 财务要求：2023年至2025年（近三年）经审计的年度财务审计报告。"

APPENDIX_TENDER = """| 7.3.1 | 履约担保形式、金额 | 履约担保的形式：银行保函、保证保险、银行转账；具体方式由双方在合同中约定。 履约担保的金额：合同总价的8% |
| 9.1 | 项目经理 | 项目经理 1 人 |
"""
APPENDIX_BID = """**（二）投标函附录**

|  |  |  |  |
| --- | --- | --- | --- |
| 序号 | 条款名称 | 约定内容 | 备注 |
| 1 | 项目经理 | 姓名： 张三 建造师证书号： 云2532023202332781 | 我方完全响应 |
| 2 | 工期 | 工期 120日历天 ，并提交合格的完工资料。 | 我方完全响应 |
| 5 | 投标保证金金额 | 人民币 8.8 万元 | 免缴纳 |
| 6 | 履约担保金额 | 缴纳中标总金额 8 的履约保证金。 | 我方完全响应 |
| 9 | 逾期完工违约金限额 | 5%签约合同价 | 我方完全响应 |
| 11 | 开工预付款金额 | 无 | 我方完全响应 |
"""

DOCS_TENDER = """**第二章 投标人须知**

3.9 投标企业须提供经单位及法定代表人签章的响应性承诺书，内容包括：（1）针对本项目无围标、串标。

**1.11分包：**本工程不允许分包。（提供不分包声明书，该声明作为投标文件的组成部分，否则作否决投标处理。）

3.9.4 投标人未被“信用中国”列入失信被执行人（提供相关网站的查询截图，并附承诺书，格式自拟）；

3.4.1 对提交无失信记录免交投标保证金的项目，投标人可在交易系统保证金缴纳页办理。投标人须知前附表规定递交投标保证金的，应按须知前附表规定递交投标保证金。

3.3.1 在评标过程中，评标委员会可以书面形式要求投标人对所提交投标文件中不明确的内容进行书面澄清或说明。

9.1 投标人不得提供虚假承诺。
"""

IDENT_TENDER = """**项目编号：YNCM-GZ-2026-14**

2.1 项目名称：宣威市2026年热水镇色卡李子洞片区高标准农田建设项目

| 1.1.4 | 项目名称 | 宣威市2026年热水镇色卡李子洞片区高标准农田建设项目 |
"""
IDENT_BID = """**宣威市2026年热水镇色卡李子洞片区高标准农田建设项目 （项目名称）**

| 15 | 项目名称：宣威市2026年热水镇片区建设项目 |  |

| 项目名称 | 宣威市2025年高标准农田改造提升项目落水镇雷营西片区 |
| 发包人名称 | 宣威市落水镇人民政府 |
| 合同价格 | 4004357.20元 |

| 项目编号 | YNCM-GZ-2026-15 |
"""

RESIDUE_BID = (
    "1.我方已仔细研究了 某项目（项目名称） 施工招标文件的全部内容，愿意以人民币（大写） 元（¥ ）的投标总报价。\n"
    "\n"
    "3.随同本投标函提交投标保证金一份，金额为人民币（大写） 捌万捌仟元整 元（¥ 88000.00 ）。\n"
    "\n"
    "![毕业证_00](images/image_1.png)\n"
    "\n"
    "![毕业证_00](images/image_1.png)投标文件正文.docx\n"
    "\n\n\n\n\n\n"
    "单位名称：XXX公司\n"
    "委托期限：____年____月____日\n"
    "开户银行： （开户银行名称）\n"
    "账 号： （账号）\n"
)

PARA = (
    "我公司郑重承诺：本项目不转包、不分包，严格按照经审批的施工组织设计组织施工，保证工程质量符合"
    "国家现行验收标准，并按合同约定工期完成全部施工内容，如有违反愿承担相应责任。特此承诺。"
)


# ---------------------------------------------------------------------------
# 财务状况表
# ---------------------------------------------------------------------------

def test_finance_table_flow_plus_fixed_exceeding_total_assets():
    items = scan_finance_tables(FINANCE_BID, FINANCE_TENDER)
    assert [p["title"] for p in items] == [
        "财务状况表 2023 年度流动资产加固定资产大于总资产",
        "财务状况表 2024 年度流动资产加固定资产大于总资产",
    ]
    first = items[0]
    assert first["code"] == PRECHECK_FINANCE and first["target_rules"] == ["B001"]
    assert first["severity"] == "major" and first["fallback"] is True
    assert first["detail"] == "流动资产 1059.95 + 固定资产 34.53 = 1094.48，大于资产总计 1083.78（超出 1.0%）。"
    assert first["location"] == "投标文件 · 2023年至2025年的财务情况（第 5 行起）"
    # 依据只列涉及的几行
    assert "第 7 行：二、净资产" not in first["basis"] and "注册资金" not in first["basis"]
    assert "三、总资产 | 万元 | 1083.78" in first["basis"] and "五、流动资产 | 万元 | 1059.95" in first["basis"]
    assert first["cover_groups"] == [["2023"], ["流动资产", "固定资产", "总资产", "资产总计"], list(rp._ISSUE_WORDS)]
    assert first["meta"]["year"] == 2023 and first["meta"]["kind"] == "composition"
    # 流动资产改小到加起来不超过总资产：这一年不再报
    fixed = scan_finance_tables(FINANCE_BID.replace("1059.95", "1040.00"), FINANCE_TENDER)
    assert [p["meta"]["year"] for p in fixed] == [2024]


def test_finance_table_balance_and_negative_equity():
    bad = FINANCE_BID.replace("| 七、负债合计 | 万元 | 419.55 |", "| 七、负债合计 | 万元 | 519.55 |")
    (item, *rest) = [p for p in scan_finance_tables(bad, "") if p["meta"].get("kind") == "balance"]
    assert item["title"] == "财务状况表 2023 年度资产不等于负债加净资产"
    assert "资产 1083.78，负债 519.55 + 净资产 664.23 = 1183.78，相差 -100（9.2%）" in item["detail"]
    assert "七、负债合计 | 万元 | 519.55" in item["basis"] and "流动资产" not in item["basis"]
    negative = [p for p in scan_finance_tables(FINANCE_BID.replace("664.23", "-664.23"), "") if p["title"].endswith("净资产为负")]
    assert [p["meta"]["year"] for p in negative] == [2023]


def test_finance_table_missing_years_and_missing_unit():
    bid = "\n".join([
        "近三年财务状况",
        "",
        "| 项目 | 2023年 | 2024年 |",
        "| --- | --- | --- |",
        "| 资产总计 | 1,083.78 | 1,206.62 |",
        "| 负债合计 | 419.55 | 396.70 |",
        "",
    ])
    items = scan_finance_tables(bid, "| 3.5.2 | 近年财务状况的  年份要求 | 2023年—2025年，2023年以后成立的公司提供成立至今。 |")
    assert [p["title"] for p in items] == ["财务状况表缺 2025 年度", "财务状况表未注明金额单位"]
    assert items[0]["detail"] == "招标文件要求 2023—2025 年的财务状况，表里只有 2023、2024 年（公司成立于所缺年份之后的，按招标文件说明即可）。"
    assert items[0]["cover_groups"][0] == ["2025"]
    assert items[1]["location"] == "投标文件 · 近三年财务状况（第 3 行起）"
    # 单位写在数据后面：算注明了单位，千分位也认得
    with_unit = scan_finance_tables(bid.replace("1,083.78", "1,083.78万元").replace("1,206.62", "1,206.62万元"), "")
    assert with_unit == []


def test_finance_table_needs_a_finance_heading_and_tender_years():
    no_heading = FINANCE_BID.split("\n", 2)[2]
    assert scan_finance_tables(no_heading, FINANCE_TENDER) == []
    assert scan_finance_tables("", FINANCE_TENDER) == [] and scan_finance_tables(None) == []
    years = rp._finance_years
    assert years(FINANCE_TENDER) == [2023, 2024, 2025]
    assert years("| 3.5.2 | 近年财务状况的  年份要求 | 2023年—2025年 |") == [2023, 2024, 2025]
    assert years("提供2021-2023 年度审计报告及财务报表") == [2021, 2022, 2023]
    assert years("投标人 2019年至今的财务状况良好") == [] and years("") == []


# ---------------------------------------------------------------------------
# 投标函附录里缺单位的数值
# ---------------------------------------------------------------------------

def test_appendix_number_without_unit_when_tender_has_one():
    (item,) = scan_appendix_units(APPENDIX_BID, APPENDIX_TENDER)
    assert item["code"] == PRECHECK_UNIT and item["target_rules"] == ["A004"] and item["severity"] == "major"
    assert item["title"] == "投标函附录「履约担保金额」只写了数 8，没有单位"
    assert item["detail"] == (
        "投标文件写作「缴纳中标总金额 8 的履约保证金。」；招标文件为「履约担保的金额：合同总价的8%」"
        "（8%）。数值相同、疑似漏写单位"
    )
    assert item["location"] == "投标文件 · 投标函附录第 9 行（履约担保金额）"
    assert item["fix"] == "按招标文件补写单位。"
    assert item["meta"] == {"value": 8.0, "tender": [8.0, "%"]}
    assert item["cover_groups"] == [["履约担保"], ["单位", "%", "％", "百分", "比例", "不一致", "不符", "漏", "缺失"]]


def test_appendix_number_that_differs_or_already_has_a_unit():
    other = scan_appendix_units(APPENDIX_BID.replace("缴纳中标总金额 8 的", "缴纳中标总金额 10 的"), APPENDIX_TENDER)
    assert [p["title"] for p in other] == ["投标函附录「履约担保金额」只写了数 10，没有单位"]
    assert other[0]["detail"].endswith("数值也与招标文件不同") and other[0]["fix"] == "按招标文件补写单位并核对取值。"
    # 自己带了单位 / 招标文件里找不到同一事项的带单位数值 / 没有投标文件：都不报
    assert scan_appendix_units(APPENDIX_BID.replace("缴纳中标总金额 8 的", "缴纳中标总金额 8% 的"), APPENDIX_TENDER) == []
    assert scan_appendix_units(APPENDIX_BID, "招标文件正文") == []
    assert scan_appendix_units("", APPENDIX_TENDER) == [] and scan_appendix_units(None) == []


# ---------------------------------------------------------------------------
# 同一事项多处取值不一致
# ---------------------------------------------------------------------------

NUMERIC_BID = """投标函

本投标有效期为 90 日历天。

| 6 | 投标有效期 | 90天 | 响应 |
| 2 | 工期 | 工期 120日历天 | 响应 |
| 2 | 施工工期 | 180日历天 | 不响应 |

**（一）类似项目情况表**

| 项目名称 | 某某工程 |
| 发包人名称 | 某某人民政府 |
| 工期 | 300日历天 |
"""


def test_numeric_consistency_across_mentions():
    (item,) = scan_numeric_consistency(NUMERIC_BID)
    assert item["code"] == PRECHECK_NUMERIC and item["target_rules"] == ["A003", "A004"]
    assert item["title"] == "「工期」在投标文件里有 2 个不同取值"
    assert item["detail"].startswith("120日历天（第 6 行）；180日历天（第 7 行）。同一事项前后取值不同")
    assert item["meta"]["values"] == [[120.0, "日历天", 6], [180.0, "日历天", 7]]
    assert item["cover_groups"] == [["工期"], ["120日历天", "180日历天", "不一致", "不同", "前后"]]
    # 投标有效期两处都是 90 天（写法不同）、业绩表里的 300 天：都不算


def test_numeric_consistency_ignores_same_value_in_other_units():
    assert scan_numeric_consistency("投标有效期：90天\n质保期：1年\n\n投标有效期为 3 个月\n保修期：12个月\n") == []
    (item,) = scan_numeric_consistency("投标有效期：90天\n\n投标有效期为 60 日历天\n")
    assert item["detail"].startswith("90天（第 1 行）；60日历天（第 3 行）")
    # 同一个值重复出现、换了写法：只算一个取值；日期里的年月日不是期限
    repeated = scan_numeric_consistency(
        "投标有效期：90天\n投标有效期为 90 日历天\n投标有效期：60天\n投标有效期：90天\n\n工期：90日历天\n"
    )
    (item,) = repeated
    assert item["title"] == "「投标有效期」在投标文件里有 2 个不同取值" and item["meta"]["values"] == [
        [90.0, "天", 1], [60.0, "天", 3],
    ]
    assert scan_numeric_consistency("") == [] and scan_numeric_consistency(None) == []


# ---------------------------------------------------------------------------
# 招标文件要求提供的声明 / 承诺
# ---------------------------------------------------------------------------

def test_required_documents_not_found_in_bid():
    items = scan_required_documents(DOCS_TENDER, "投标文件正文")
    assert [p["title"] for p in items] == [
        "招标文件要求提供「单位及法定代表人签章的响应性承诺书」，投标文件里没有检索到",
        "招标文件要求提供「不分包声明书」，投标文件里没有检索到",
    ]
    (reply, nosub) = items
    assert reply["code"] == PRECHECK_DOCUMENT and reply["target_rules"] == ["A009", "A012"]
    assert reply["severity"] == "minor" and reply["location"] == "招标文件 · 第二章 投标人须知 · 第 3.9 条"
    assert reply["detail"] == (
        "「投标企业须提供经单位及法定代表人签章的响应性承诺书，内容包括：（1）针对本项目无围标、串标。」。"
        "程序按「单位及法定代表人签章承诺书」「单位及法定代表人签章声明」「单位及法定代表人签章承诺」"
        "在投标文件全文里没有找到；换了说法或是扫描件的请以原文为准。"
    )
    assert reply["fix"] == "确认投标文件是否附了这份材料；没有的补上，换了说法的在报告里写明实际位置。"
    assert reply["cover_groups"] == [["单位及法定代表人签章", "定代表人签章", "单位", "法定代表人签章", "响应性"]]
    assert nosub["location"].endswith("第 1.11 条") and nosub["cover_groups"] == [["不分包", "分包"]]
    assert nosub["meta"]["needles"] == [
        "不分包声明书", "不分包声明", "不分包承诺", "不分包保证", "不分包说明",
        "分包声明书", "分包声明", "分包承诺", "分包保证", "分包说明",
    ]


def test_required_documents_found_under_another_name_or_not_a_requirement():
    # 「响应性承诺书」「不转包、分包声明」：换了说法也算检索到
    found = "## 响应性承诺书\n\n**不转包、分包声明**\n保证不转包不分包。"
    assert scan_required_documents(DOCS_TENDER, found) == []
    # 只找到其中一份
    (left,) = scan_required_documents(DOCS_TENDER, "## 响应性承诺书")
    assert "不分包声明书" in left["title"]
    # 否定句、泛指、转述、招标人 / 评标委员会的行为、泛称（相关网站的查询截图 / 格式自拟的承诺书）都不算要求
    for sentence in (
        "9.1 投标人不得提供虚假承诺。",
        "3.4.1 对提交无失信记录免交投标保证金的项目，投标人可在交易系统保证金缴纳页办理。",
        "投标人须知前附表规定递交投标保证金的，应按须知前附表规定递交投标保证金。",
        "评标委员会可以书面形式要求投标人对所提交投标文件中不明确的内容进行书面澄清或说明。",
        "招标人提供的无拖欠承诺书格式见附件。",
        "3.9.4 投标人未被列入失信被执行人（提供相关网站的查询截图，并附承诺书，格式自拟）；",
        "投标人须提供书面说明。",
    ):
        assert scan_required_documents(sentence, "投标文件正文") == [], sentence
    assert scan_required_documents("", "x") == [] and scan_required_documents(DOCS_TENDER, "") == []


# ---------------------------------------------------------------------------
# 项目名称 / 编号
# ---------------------------------------------------------------------------

def test_name_and_number_mismatch_ignoring_past_project_tables():
    items = scan_name_number(IDENT_TENDER, IDENT_BID)
    assert [(p["title"], p["location"]) for p in items] == [
        ("投标文件「项目名称」写作「宣威市2026年热水镇片区建设项目」，与招标文件不一致", "投标文件 第 3 行"),
        ("投标文件「项目编号」写作「YNCM-GZ-2026-15」，与招标文件不一致", "投标文件 第 9 行"),
    ]
    (name, number) = items
    assert name["code"] == PRECHECK_NAME_NUMBER and name["target_rules"] == ["A011"] and name["severity"] == "major"
    assert name["detail"] == (
        "招标文件项目名称为「宣威市2026年热水镇色卡李子洞片区高标准农田建设项目」。逐处核对：这一处是写错了，"
        "还是在引用别的项目（如业绩）。"
    )
    assert name["cover_groups"] == [["片区建设项目"]]
    assert number["detail"].startswith("招标文件项目编号为「YNCM-GZ-2026-14」。")
    assert number["cover_groups"] == [["YNCMGZ202615"]]
    assert number["meta"] == {"expected": "YNCM-GZ-2026-14", "value": "YNCMGZ202615"}


def test_name_and_number_when_everything_matches():
    right = IDENT_BID.replace("宣威市2026年热水镇片区建设项目", "宣威市2026年热水镇色卡李子洞片区高标准农田建设项目")
    right = right.replace("YNCM-GZ-2026-15", "YNCM-GZ-2026-14")
    assert scan_name_number(IDENT_TENDER, right) == []
    # 名称是招标文件名称的一部分（省了后缀）不算错；招标文件里没写名称 / 编号就不比
    assert scan_name_number(IDENT_TENDER, "**宣威市2026年热水镇色卡李子洞片区 （项目名称）**\n") == []
    assert scan_name_number("招标公告正文", IDENT_BID) == []
    assert scan_name_number(IDENT_TENDER, "") == [] and scan_name_number(None, None) == []


# ---------------------------------------------------------------------------
# 模板残留 / 近似重复段落
# ---------------------------------------------------------------------------

def test_template_residue_single_and_grouped():
    items = scan_template_residue(RESIDUE_BID)
    assert [(p["title"], p["location"]) for p in items] == [
        ("第 1 行有 2 处疑似模板残留", "投标文件 第 1 行"),
        ("疑似模板残留（文件名残留）：「投标文件正文.docx」", "投标文件 第 7 行"),
        ("第 14–17 行有 4 处疑似模板残留", "投标文件 第 14–17 行"),
    ]
    (two, filename, block) = items
    assert all(p["code"] == PRECHECK_RESIDUE and p["target_rules"] == ["A001", "A013"] for p in items)
    assert two["severity"] == "minor" and two["detail"] == "「（大写）」（斜杠 / 空括号占位）；「（¥ ）」（斜杠 / 空括号占位）。"
    # 已经填了金额的「（大写） 捌万捌仟元整」、图片 alt 里的文件名不算
    assert filename["fix"] == "删掉残留的文件名 / 附件说明，改成正文的表述。"
    assert filename["cover_groups"] == [["投标文件正文", "文件名", "残留"]]
    assert block["detail"] == "第 14 行「XXX」；第 15 行「____」；第 16 行「（开户银行名称）」；第 17 行「（账号）」。"
    assert block["meta"]["lines"] == [14, 15, 16, 17] and block["meta"]["label"] == "字母 / 叉号占位"
    assert scan_template_residue("") == [] and scan_template_residue(None) == []


def test_template_residue_skips_signature_hints_and_merges_repeats():
    # 电子签名 / 签章是电子招投标系统的固定格式（签名是图片或电子签名，正文里看不出来）；写明不适用的不算
    standard = "\n".join([
        "**法定代表人或委托代理人： （电子签名）**",
        "投 标 人： 某公司 （电子签章）",
        "投标人： / （电子签章）",
        "授权代理人： / （姓名全称签字或电子签名）",
        "备注：（无）",
        "其他：（/）",
    ])
    assert scan_template_residue(standard) == []
    # 同一种残留在一篇里反复出现（每张表的报价栏都没填）：合成一条
    repeated = "\n\n\n\n\n\n\n".join(["投标总报价（大写） 元（¥ ）"] * 3)
    (item,) = scan_template_residue(repeated)
    assert item["title"] == "第 1、8、15 行有 6 处同样的模板残留"
    assert item["detail"] == "「（大写）」等出现在第 1、8、15 行。"
    assert item["location"] == "投标文件 · 多处" and item["meta"]["lines"] == [1, 8, 15]


def test_duplicate_paragraphs():
    url = "https://ggzy.yn.gov.cn/ynggfwpt-home-web/#/tradeHall/tradeDetail?guid=eedaf62f-80cd-424f-9a38-61493614a145&colCode=1"
    text = "\n\n".join([PARA, PARA.replace("国家现行", "国家现行有关"), url, url, "另一段内容完全不同的文字。" * 12])
    (item,) = scan_duplicate_paragraphs(text)
    assert item["code"] == PRECHECK_DUPLICATE and item["target_rules"] == ["A013"] and item["severity"] == "minor"
    assert item["title"] == "第 1 行与第 3 行两段内容近似重复"
    assert item["location"] == "投标文件 第 1 行、第 3 行" and item["meta"]["lines"] == [1, 3]
    assert item["meta"]["similarity"] >= 0.9                       # 网址行重复不算
    different = "我方承诺在本项目建设期内服从发包人及监理单位的统一管理，按时支付施工人员工资，不发生拖欠，并按规定购买安全生产责任保险。"
    assert scan_duplicate_paragraphs("\n\n".join([PARA, different]), min_len=40) == []
    assert scan_duplicate_paragraphs("") == [] and scan_duplicate_paragraphs(None) == []


# ---------------------------------------------------------------------------
# 覆盖核对、兜底明细、入口编排
# ---------------------------------------------------------------------------

def test_cover_groups_and_fallback_rows_for_numeric_prechecks():
    p = scan_finance_tables(FINANCE_BID, FINANCE_TENDER)[1]            # 2024 年
    assert p["fallback"] is True and p["match_keys"] == ["2024", "流动资产", "固定资产", "总资产", "资产总计", *rp._ISSUE_WORDS]
    # 每一组里至少有一个词出现才算提到：年份、涉及的两项、"大于 / 不一致"
    assert precheck_covered(p, "2024年流动资产加固定资产大于总资产，录入有误")
    assert not precheck_covered(p, "2023年流动资产加固定资产大于总资产")
    assert not precheck_covered(p, "2024年财务数据经核对无误")
    assert uncovered_prechecks([p], "2024 年流动资产 + 固定资产大于总资产") == []
    (missed,) = uncovered_prechecks([p], "2024年财务数据无误")
    (row,) = fallback_findings([missed], "", rule_doc_name="B001 资格要求检查.md")
    assert set(row) == {
        "rule_doc_name", "check_item_name", "requirement_key", "requirement_content", "bid_content",
        "is_compliant", "severity", "explanation", "suggestion",
    }
    assert row["check_item_name"] == PRECHECK_CHECK_ITEM and row["rule_doc_name"] == "B001 资格要求检查.md"
    assert row["severity"] == "major" and row["is_compliant"] is False and row["bid_content"] is None
    assert row["explanation"] == (
        "财务状况表 2024 年度流动资产加固定资产大于总资产：流动资产 1136.52 + 固定资产 95.81 = 1232.33，"
        "大于资产总计 1206.62（超出 2.1%）。 AI 审查报告未提及这一处，请人工对照原件确认。"
    )
    assert row["requirement_key"] == "precheck_finance_table_B001_001" and row["suggestion"] == p["fix"]
    # 小事按条目自带的等级
    minor = scan_template_residue(RESIDUE_BID)[0]
    (row,) = fallback_findings([minor], "", rule_doc_name="A001 x.md")
    assert row["severity"] == "minor" and row["requirement_key"] == "precheck_template_residue_A001_001"


def test_build_prechecks_runs_only_scanners_whose_rules_are_selected(tmp_path, monkeypatch):
    tender = tmp_path / "t.md"
    tender.write_text("3.8 财务要求：2023年—2025年\n\n| 7.3.1 | 履约担保金额 | 履约担保的金额：合同总价的8% |\n", encoding="utf-8")
    bid = tmp_path / "b.md"
    bid.write_text(
        FINANCE_BID + "\n\n| 序号 | 条款名称 | 约定内容 |\n| --- | --- | --- |\n| 6 | 履约担保金额 | 缴纳中标总金额 8 的履约保证金。 |\n"
        "\n愿意以人民币（¥ ）的投标总报价\n",
        encoding="utf-8",
    )
    docs = ([("t", str(tender))], [("b", str(bid))])

    def codes(selected):
        return sorted({p["code"] for p in build_prechecks(*docs, selected_rules=selected)})

    assert codes(None) == sorted([PRECHECK_FINANCE, PRECHECK_RESIDUE, PRECHECK_UNIT])
    assert codes(["A004 商务响应检查.md", "B001 资格要求检查.md"]) == sorted([PRECHECK_FINANCE, PRECHECK_UNIT])
    assert codes(["A013 语言与逻辑检查.md"]) == [PRECHECK_RESIDUE]         # 模板残留投给 A001 和 A013
    assert codes(["E001 签字盖章检查.md"]) == []

    # 一个扫描器抛异常只是少它的线索
    def boom(*_args):
        raise RuntimeError("scanner down")

    monkeypatch.setattr(rp, "scan_finance_tables", boom)
    assert codes(None) == sorted([PRECHECK_RESIDUE, PRECHECK_UNIT])
    assert codes(["B001 资格要求检查.md"]) == []


def test_precheck_items_are_json_like():
    import json

    items = [
        *scan_finance_tables(FINANCE_BID, FINANCE_TENDER),
        *scan_appendix_units(APPENDIX_BID, APPENDIX_TENDER),
        *scan_required_documents(DOCS_TENDER, "投标文件正文"),
        *scan_name_number(IDENT_TENDER, IDENT_BID),
        *scan_template_residue(RESIDUE_BID),
    ]
    assert items
    for p in items:
        assert set(p) == {
            "code", "target_rules", "severity", "title", "detail", "location", "basis", "fix",
            "match_keys", "cover_groups", "fallback", "meta",
        }
        json.dumps(p)
        assert p["target_rules"] and p["location"] and p["title"] and p["fix"] and p["detail"]
        assert p["severity"] in ("major", "minor") and p["fallback"] is True
        assert all(g for g in p["cover_groups"])


def test_precheck_target_rules_are_real_rule_docs():
    """线索投给的规则必须是规则库里真有的文档（A012 / A013 是 2026-12-05 新加的两条）."""
    from pathlib import Path

    url = "https://ggzy.yn.gov.cn/ynggfwpt-home-web/#/tradeHall/tradeDetail?guid=eedaf62f-80cd-424f-9a38-61493614a145&colCode=1"
    items = [
        *scan_finance_tables(FINANCE_BID, FINANCE_TENDER),
        *scan_appendix_units(APPENDIX_BID, APPENDIX_TENDER),
        *scan_numeric_consistency(NUMERIC_BID),
        *scan_required_documents(DOCS_TENDER, "投标文件正文"),
        *scan_name_number(IDENT_TENDER, IDENT_BID),
        *scan_template_residue(RESIDUE_BID),
        *scan_duplicate_paragraphs("\n\n".join([PARA, PARA.replace("国家现行", "国家现行有关"), url, url])),
    ]
    targeted = {rule for p in items for rule in p["target_rules"]}
    assert targeted == {"A001", "A003", "A004", "A009", "A011", "A012", "A013", "B001"}
    rule_codes = {path.name.split(" ", 1)[0] for path in (Path(__file__).resolve().parents[2] / "docs" / "rules-all").glob("*.md")}
    assert targeted <= rule_codes
