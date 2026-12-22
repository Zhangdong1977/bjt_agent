# -*- coding: utf-8 -*-
"""审读-修订轮的招标原文证据与回查门禁（2026-12-21 复盘 50 号 §六）——纯逻辑测试，不连库/Redis/模型。

生产事故（审读任务 ec41cf6e，学生作业本采购标）：审读/修订 prompt 里叫「招标要求原文」的那一段只是
解读要点的前 20 条，公告最高限价表里的成品尺寸 185mm×260mm、评分表的「★项 15 分 / ▲项 10 分」、
第 23 条要点（合同期满前 30 日考核续签）都不在里面——审读据此断言「招标要求原文未给出 / 无依据 /
虚构」，修订照办，20 个修订章把招标明文删了；修订还把软件标的口径词写进了印刷标。本文件覆盖：
- 要点区带项目概况与评分标准、不再截到 20 条、如实标注是系统归纳；
- 招标原文索引：跨行短语、中文数字、带前文的片段都检索得到；原文片段的合并与预算；
- 回查门禁：断言「招标文件未给出 X」而 X 在原文里检索得到 → 降为 low；非缺席断言、引原文的短语不动；
- 修订回看：被质疑且原文里有的规格/分值/时限被修订稿删了 → 判为丢失；
- 提示词：非软件标不写能力三态口径词，软件标不变，招标明文规则与措辞铁律都在。
"""
from __future__ import annotations

import pytest

from backend.agent import bid_review_evidence as ev
from backend.agent import bid_wizard_agent as wiz

# 合成招标文件解析文本：模仿 PDF 抽取在短语中间换行的真实形态（「后5\n个日历日内」）
TENDER = """青苏职中2027年—2029年学生作业本采购项目比选公告
表1  采购清单及最高限价
序号 采购内容 产品规格 最高限价单价（元）
1
作业本
185mm×260mm，30张（单面印刷）
1.00
2.质量标准
（1）作业本必须是全新的，质量应符合GB 40070—
2021《儿童青少年学习用品近视防控卫生要求》、QB/T 1437
—2023《课业簿册》。
四、商务要求
中选人应在收到中选通知后30日内签订书面合同。
2.交货期：合同签订生效，学校发出《交货通知书》后5
个日历日内完成交货。
付款方式：每批次验收合格后30
个工作日内支付。
3.产品出现质量问题的，供应商应在接到采购人通知后1
小时内响应，2小时内到达现场对产品进行替换。
采购人应在收到异议后十日内书面答复。
综合评分表
2 技术参数及质量标
准响应 25
★项全部满足得15 分，任一项不满足作无效处理；▲项
及质量标准逐项响应，全部满足得10 分，每有一项负偏
离扣2 分，扣完为止。
（三）合同一年一签。每年度合同期满前30日，比选人
对供应商的供货质量、交货时效、售后响应、履约诚信等进
行考核；考核合格且下一年度预算已落实的，双方签订下一
年度合同。
"""


def _line_of(needle: str) -> int:
    return next(i for i, line in enumerate(TENDER.split("\n"), 1) if needle in line)


@pytest.fixture(scope="module")
def evidence() -> ev.TenderEvidence:
    return ev.TenderEvidence(TENDER)


def _norms(text: str) -> list[str]:
    return [token.norm for token in ev.extract_tokens(text)]


def _kinds(text: str) -> dict[str, str]:
    return {token.norm: token.kind for token in ev.extract_tokens(text)}


# ------------------------------------------------------------------ 事实片段抽取


def test_dimension_is_one_token_and_units_are_normalized():
    assert _norms("成品尺寸均为185mm×260mm") == ["185mmx260mm"]
    assert _norms("出现“成品尺寸185毫米×260毫米”") == ["成品尺寸185mmx260mm", "185mmx260mm"]
    assert _kinds("成品尺寸均为185mm×260mm") == {"185mmx260mm": "dim"}


def test_numbers_inside_quotes_are_still_extracted():
    # 「期满前30日…」整句在原文里找不到（原文措辞不同），「30日」找得到——引号不能把里面的数值盖掉
    norms = _norms("“每年度合同期满前30日接受采购人考核，考核合格方可续签”系招标要求原文未规定")
    assert "30日" in norms


def test_duration_units_day_vs_tian_and_optional_ge():
    norms = _norms("交货期为5个日历日，质量问题1小时内响应，3天内完成整改")
    assert norms == ["5日历日", "1小时", "3日"]


def test_standard_codes_and_generic_units():
    kinds = _kinds("质量应符合GB 40070—2021与T/JYBZ 006—2018，共3项")
    assert kinds == {"gb40070-2021": "code", "t/jybz006-2018": "code", "3项": "generic"}


def test_pure_year_is_skipped():
    assert "2027年" not in _norms("2027年—2029年学生作业本采购项目")


def test_quote_introduced_as_tender_text_is_flagged_with_its_numbers():
    tokens = {token.norm: token for token in ev.extract_tokens(
        "招标要求原文仅规定“成品尺寸偏差±1.5毫米以内”，未给出185mm×260mm"
    )}
    assert tokens["成品尺寸偏差±1.5mm以内"].tender_quote is True
    assert tokens["1.5mm"].tender_quote is True
    assert tokens["185mmx260mm"].tender_quote is False


# ------------------------------------------------------------------ 招标原文索引


def test_cross_line_phrase_is_found(evidence):
    # 解析文本在「后5」与「个日历日内」之间换行：按行建索引永远检索不到
    assert evidence.has(ev.Token(norm="5日历日", raw="5个日历日", kind="num"))


def test_chinese_numeral_variant_is_found(evidence):
    # 原文只写了「十日内」，没有阿拉伯数字写法
    assert evidence.has(ev.Token(norm="10日", raw="10日", kind="num"))


def test_context_variant_wins_over_bare_token(evidence):
    # 裸「30日」最先出现在「收到中选通知后30日内」；带前文「期满前30日」应命中续签条款那一行
    bare_line = _line_of("收到中选通知后30日内")
    renewal_line = _line_of("每年度合同期满前30日")
    assert bare_line < renewal_line
    token = ev.extract_tokens("每年度合同期满前30日接受采购人考核")[0]
    assert token.norm == "30日" and token.ctx.endswith("期满前")
    assert evidence.line_number(token) == renewal_line
    assert evidence.line_number(ev.Token(norm="30日", raw="30日", kind="num")) == bare_line


def test_excerpts_merge_overlapping_windows_and_list_hits(evidence):
    tokens = ev.extract_tokens("★项全部满足得15分，▲及质量标准得10分；成品尺寸185mm×260mm")
    excerpts = evidence.excerpts(tokens)
    scores = next(item for item in excerpts if "15分" in item["hits"])
    assert "10分" in scores["hits"]          # 同一句话的两个命中合成一条
    assert "★项全部满足得15 分" in scores["text"]
    size = next(item for item in excerpts if "185mm×260mm" in item["hits"])
    assert size["line"] == _line_of("185mm×260mm，30张") and size["line"] != scores["line"]


def test_excerpts_respect_budget(evidence):
    tokens = ev.extract_tokens("★项全部满足得15分；成品尺寸185mm×260mm；交货期5个日历日")
    assert len(evidence.excerpts(tokens, max_lines=1)) == 1
    assert len(evidence.excerpts(tokens, max_chars=1)) == 1      # 预算再小也至少给一条


def test_render_evidence_is_honest_when_nothing_found(evidence):
    text = ev.render_evidence(evidence.excerpts(ev.extract_tokens("质保期为87个月")))
    assert "没有检索到" in text and "不等于招标文件没有规定" in text


# ------------------------------------------------------------------ 缺席断言判定


@pytest.mark.parametrize("issue", [
    "招标要求原文仅规定“成品尺寸偏差±1.5毫米以内”，未给出185mm×260mm这一具体成品尺寸；正文将其作为采购人既定规格反复引用，属于擅自限定规格/虚构参数。",
    "“每年度合同期满前30日接受采购人考核”系招标要求原文未规定的续签程序，属未经确认的虚构表述。",
    "正文写死“★项全部满足得15分”，但招标要求原文仅明确技术参数及质量标准响应25分，未明确15分构成，属无依据自评得分。",
    "“比选文件把售后服务方案列为独立评分项，满分10分”在所提供的招标要求原文与编写需求中均无出处，属疑似虚构评分口径。",
    "在招标要求原文中无对应设置，属无依据自创考核节点。",
    "招标要求原文仅规定成品尺寸偏差±1.5毫米以内，未规定统一成品尺寸；正文直接写死185mm×260mm。",
    "采购人名称后括注‘××综合高级中学’，招标要求原文与口径卡均未出现该名称。",
    "引入招标未要求的「单值偏差」口径。",
])
def test_absence_claims_are_detected(issue):
    assert ev.is_absence_claim(issue) is True


@pytest.mark.parametrize("issue", [
    "本节作为骑马钉装订控制专节，通篇未回应招标技术要求中「装订符合 T/JYBZ 006—2018」这一明文要求，属关键要求漏响应。",
    "招标要求原文为「封面、封底使用规范字体，不得嵌入商业广告信息」，表中将要求改写成「不嵌入非教学用途的图样」，存在被判定未按原文响应的废标风险。",
    "该评分项属口径-待确认事项，正文却把尚未取得的报告写成既成事实，与口径卡「未确认前不得写具体指标，严禁虚构」相矛盾；招标文件已将虚假响应列为取消中选资格情形。",
    "招标要求原文为「合同签订前须将第三方检测报告原件交采购人查验」，本节写成「交货前」，承诺节点后移。",
    "本节仅列三项国标，未说明T/JYBZ 006—2018的★/▲归类与响应位置。",
    "将招标要求原文‘1小时内响应、2小时内到达现场替换产品’写成‘2小时内到达现场确认’，存在被判负偏离的风险。",
    # 真实模型回放里被误伤过的一条：否定的是评审结论（「可能被认定未提供」），不是招标文件
    "该表述暗示递交比选申请文件时尚未取得检测报告，与表 2-1 序号 4「提交比选申请文件时一并提供」及招标「比选申请文件须附报告复印件并加盖单位公章」的要求自相矛盾，可能被认定未提供检测报告而丢掉6分。",
    # 对照草稿写错的「擅自」不算无依据断言
    "将招标要求原文‘1小时内响应、2小时内到达现场替换产品’写成‘2小时内到达现场确认’，属擅自弱化承诺。",
    # 引用口径卡的「严禁虚构」不算
    "招标文件将虚假响应列为否决情形，与口径卡「未确认前不得写成既成事实，严禁虚构」相矛盾。",
])
def test_other_findings_are_not_absence_claims(issue):
    assert ev.is_absence_claim(issue) is False


# ------------------------------------------------------------------ 回查门禁


def _finding(node_id: str, severity: str, issue: str) -> dict:
    return {"node_id": node_id, "severity": severity, "where": "第 1 段", "issue": issue}


def test_guard_downgrades_only_contradicted_absence_findings(evidence):
    findings = [
        _finding("1.1", "high", "招标要求原文未给出185mm×260mm这一具体成品尺寸，属无依据参数。"),
        _finding("1.2", "high", "招标文件未规定每学期开展8次消防演练，正文自行承诺。"),
        _finding("1.3", "high", "招标要求原文为「1小时内响应、2小时内到达现场替换产品」，本节写成「2小时内到达现场确认」。"),
        _finding("1.4", "low", "招标文件未给出成品幅面数值185mm×260mm。"),
        _finding("1.5", "high", "招标要求原文仅规定“成品尺寸偏差±1.5毫米以内”，应删除该句。"),
    ]
    kept, downgraded = ev.guard_absence_findings(findings, evidence)
    assert [item["node_id"] for item in downgraded] == ["1.1"]
    assert [item["severity"] for item in kept] == ["low", "high", "high", "low", "high"]
    assert kept[0]["issue"].startswith("〔系统回查招标原文：「185mm×260mm」在招标文件中有原文命中")
    assert kept[0]["issue"].endswith("属无依据参数。")
    assert findings[0]["severity"] == "high"          # 入参不被就地修改


def test_guard_does_not_count_tender_quotes_as_hits(evidence):
    # 引号里是招标原话（审读手里已有的出处），其中的数值不算「被质疑的取值在原文里有」
    findings = [_finding("2.1", "high", "招标要求原文仅规定“★项全部满足得15 分”，未给出15分的构成明细，应删除自评得分。")]
    kept, downgraded = ev.guard_absence_findings(findings, evidence)
    assert downgraded == [] and kept[0]["severity"] == "high"


def test_guard_accepts_variant_spellings(evidence):
    findings = [_finding("2.2", "medium", "招标文件未规定10日内书面答复，正文自行承诺。")]
    kept, downgraded = ev.guard_absence_findings(findings, evidence)
    assert len(downgraded) == 1 and kept[0]["severity"] == "low"


def test_guard_does_not_double_prefix_and_is_noop_without_evidence():
    prefixed = _finding("3.1", "low", "〔系统回查招标原文：「185mm×260mm」在招标文件中有原文命中〕招标文件未给出185mm×260mm。")
    kept, downgraded = ev.guard_absence_findings([prefixed], ev.TenderEvidence(TENDER))
    assert kept == [prefixed] and downgraded == []

    findings = [_finding("1.1", "high", "招标要求原文未给出185mm×260mm这一具体成品尺寸。")]
    assert ev.guard_absence_findings(findings, None) == (findings, [])
    assert ev.guard_absence_findings(findings, ev.TenderEvidence("")) == (findings, [])


# ------------------------------------------------------------------ 修订回看


BEFORE = (
    "# 1.1 项目概况\n\n采购品种为作业本、英语本、作文本三类，成品尺寸均为185mm×260mm。"
    "每年度合同期满前30日接受采购人考核，考核合格且下一年度预算已落实方可续签。"
)
ABSENCE_ISSUE = "招标要求原文未给出185mm×260mm这一具体成品尺寸，属无依据参数；「期满前30日考核续签」系原文未规定。"
CORRECTION_ISSUE = "招标要求及口径卡明确为“紧急增加补货3个工作日”，本节写成3个日历日，承诺口径冲突。"


def test_lost_tender_facts_flags_deleted_tender_values(evidence):
    after = "# 1.1 项目概况\n\n采购品种为作业本、英语本、作文本三类。"
    lost = [token.norm for token in ev.lost_tender_facts(BEFORE, after, ABSENCE_ISSUE, evidence)]
    assert lost == ["185mmx260mm", "30日"]


def test_kept_or_paraphrased_values_are_not_lost(evidence):
    after = (
        "# 1.1 项目概况\n\n采购品种为作业本、英语本、作文本三类，成品尺寸均为185毫米×260毫米。"
        "每年度合同期满前30天接受采购人考核，考核合格方可续签。"
    )
    assert ev.lost_tender_facts(BEFORE, after, ABSENCE_ISSUE, evidence) == []


def test_correction_type_finding_may_remove_a_mistaken_value(evidence):
    before = "紧急补货按不迟于接到通知后3个日历日完成。"
    after = "紧急补货按不迟于接到通知后3个工作日完成。"
    assert ev.lost_tender_facts(before, after, CORRECTION_ISSUE, evidence) == []


def test_value_the_finding_never_mentioned_is_not_looked_at(evidence):
    after = "# 1.1 项目概况\n\n每年度合同期满前30日接受采购人考核。"
    issue = "招标要求原文未给出成品尺寸的具体数值。"
    assert ev.lost_tender_facts(BEFORE, after, issue, evidence) == []


def test_lost_tender_facts_needs_evidence():
    assert ev.lost_tender_facts(BEFORE, "", ABSENCE_ISSUE, None) == []


# ------------------------------------------------------------------ 要点区


def _analysis() -> dict:
    return {
        "basic": {
            "project_name": "××职业中专学校（××综合高级中学）2027年-2029年学生作业本采购项目",
            "budget": "作业本（185mm×260mm，30张单面印刷）1.00元",
        },
        "scoring_items": [
            {"title": "比选报价", "weight": "30分", "criteria": "最低者为评标基准价得30分。"},
            {"title": "技术参数及质量标准响应", "weight": "25分", "criteria": "★项全部满足得15分，▲项及质量标准全部满足得10分。"},
        ],
        "tender_requirements": ["第%d条需求要点" % number for number in range(1, 24)]
        + ["每年度合同期满前30日进行考核，考核合格方可续签。"],
    }


def test_context_carries_basic_scores_and_all_requirements():
    text = ev.tender_context_text(_analysis())
    assert "185mm×260mm" in text                 # 项目概况（最高限价表）
    assert "★项全部满足得15分" in text            # 评分标准
    assert "全部满足得10分" in text
    assert "第22条需求要点" in text and "期满前30日" in text   # 不再截到前 20 条
    assert "系统从招标文件归纳的要点，不是原文" in text


def test_context_of_legacy_analysis_is_empty():
    assert ev.tender_context_text(None) == ""
    assert ev.tender_context_text({"basic": None}) == ""


def test_tender_requirements_text_delegates_to_context():
    assert wiz.tender_requirements_text(_analysis()) == ev.tender_context_text(_analysis())
    assert wiz.tender_requirements_text(None) == ""


# ------------------------------------------------------------------ 提示词


def test_findings_template_has_evidence_and_confirm_placeholders():
    template = wiz.REVIEW_FINDINGS_USER_TEMPLATE
    assert "__TENDER_EVIDENCE_TEXT__" in template and "__CONFIRM_WORDING__" in template
    assert "## 招标要求原文（" not in template
    assert "招标要求要点（系统归纳，不是原文" in template
    assert "AI 味" in template and "对话语气" in template


def test_confirm_wording_follows_subject_type():
    assert "本项目建设内容" in wiz.confirm_wording(True)
    assert "本项目建设内容" in wiz.confirm_wording(None)
    neutral = wiz.confirm_wording(False)
    assert "不写「本项目建设内容」" in neutral and "confirm 态条目写" not in neutral


def test_revise_prompt_stance_follows_subject_type():
    software = wiz.review_revise_system_prompt(True)
    neutral = wiz.review_revise_system_prompt(False)
    assert software == wiz.REVIEW_REVISE_SYSTEM_PROMPT
    assert wiz._REVISE_STANCE_SOFTWARE in software and wiz._REVISE_STANCE_SOFTWARE not in neutral
    assert "本标不是软件项目" in neutral
    for prompt in (software, neutral):
        assert wiz._REVISE_TENDER_FACTS_RULES in prompt
        assert wiz._WIZARD_WORDING_RULES in prompt
        assert "不得自行改排" in prompt and "编号由系统统一编排" in prompt


def test_non_software_reader_prompt_never_asks_for_stance_wording():
    neutral = wiz.REVIEW_FINDINGS_USER_TEMPLATE.replace("__CONFIRM_WORDING__", wiz.confirm_wording(False))
    software = wiz.REVIEW_FINDINGS_USER_TEMPLATE.replace("__CONFIRM_WORDING__", wiz.confirm_wording(True))
    assert "confirm 态条目写「本项目建设内容" not in neutral
    assert "confirm 态条目写「本项目建设内容（具体规则需求确认阶段固化）」" in software


def test_tender_evidence_block_without_evidence_says_so():
    assert "未取到招标文件解析文本" in wiz.tender_evidence_block(None, "成品尺寸185mm×260mm")
    assert "未取到招标文件解析文本" in wiz.tender_evidence_block(ev.TenderEvidence(""), "x")


def test_tender_evidence_block_retrieves_for_chapter_and_findings():
    block = wiz.tender_evidence_block(
        ev.TenderEvidence(TENDER), "成品尺寸均为185mm×260mm。", extra="招标要求原文未给出5个日历日。"
    )
    assert "185mm×260mm" in block and "5个日历日" in block and "解析文本第" in block
