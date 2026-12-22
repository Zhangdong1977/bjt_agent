# -*- coding: utf-8 -*-
"""「上传后在平台加盖 CA 电子签章」流程下的签章结论守卫（2026-12-21 复盘 50 号 §三）——纯逻辑测试，不连库。

生产事实：招标文件规定投标文件用平台制作工具制作、上传后逐页加盖 CA 电子签章，送审的 Word 草稿里
本来就不该有单位章；E001 照报「未加盖公章」并被判定表升成 critical + 涉废标（`0b776e0e` 16 条、
上期 `c08d1a37` 3 条，没有一条经得起对照招标文件的签章条款）。本文件覆盖：
- 招标文件是否规定了平台后置签章流程：两份出事的招标文件的写法命中；纸质递交、合同双方电子签约、
  「公章（或电子印章）」二选一、只提醒办 CA 的不命中；
- 2026-12-21 用生产近 30 天 309 份招标文件实测后收细的几处（写法都取自真实招标文件）：军队采购网
  通用正文之后项目专用文件写明「不需要 CA 数字证书 / 暂不进行电子签章」的不算；「逐页加盖公章（鲜章）」
  不算线索；招标人自己提交的电子签章文件、澄清说明文件的电子签章不算；「CA 签字确认」不是签章；
  「无需逐页电子签章」「暗标部分不得进行电子签章」「XML 格式不需要加盖」这类局部否定不推翻整体；
- 守卫把 E001 的结论分两档：单位章缺失类降为 minor、不涉废标、不标待确认；纯签字类改为 major + 待确认
  （委托代理人签字多数要线下手写后扫描插入）；其它行不动；
- 接在汇总层 stage1 末尾（判定表之后、总体报告组装之前）；文件里已检出投标人印章或解析出 PDF 签章注释
  时不降；报告说明与 stats / 日志可见。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from backend.agent.report_agent import rejection_level_from_items
from backend.services.review_consolidation import e_seal as es
from backend.services.review_consolidation.pipeline import (
    ConsolidationContext,
    ConsolidationOptions,
    finish,
    log_line,
    run_stage1,
)

# 两份出事的招标文件里的原文形态（PDF 解析后行很短，这里保留换行）
SHANGCHENG = """5.3 供应商须使用电子交易系统提供的响应文件制作工具进行电子响应文件的制作，并在
响应文件递交截止时间前通过“某省国企阳光招采服务平台”上传经CA 密钥签章和加密的
电子响应文件（.EJYTF 格式），加密电子响应文件逾期上传的，采购人不予受理。
（4）投标文件格式中明确要求投标人法定代表人或其委托代理人签字之处，如法定代
表人签字，必须使用CA 数字证书电子签（印）章；明确要求投标人加盖单位章之处，必须加盖单位CA 数字证书电子签（印）章。
"""
JINZHOU = """| 3.2.4 | 投标文件的盖章或者签字 | 1.通过邮银易采下载投标客户端，在主文件处导入投标文件PDF版，在附件处导入其可编辑版，将文件逐页加盖电子签章，使用CA加密后生成.etnd格式的电子投标文件。 2.授权委托书须经法定代表人和委托代理人同时签字后，扫描为PDF格式随主文件一并上传后加盖电子签章。 |
| 2.4.1 | 投标人提出澄清问题的方式 | 将可编辑版和加盖投标人公章或经CA签章的扫描件压缩打包上传至平台。 |
"""
PAPER = """比选申请文件须密封递交，封口加盖印章并注明项目名称、包号、申请人全称及“正本”“副本”字样。
比选申请文件所列资料均须加盖单位公章（鲜章），文件为一式二份。
"""
CONTRACT_E_SIGN = """12.1.2 双方以电子签章形式签署本合同。乙方以甲方认可的认证证书、密码等电子签章形式通过平台完成电子指令交换。本合同应于甲乙双方加盖电子印章之日起生效。
"""
# 军队采购网（物资服务招投标系统）的通用正文 + 项目专用文件
ARMY_BODY = """15.投标文件的签章、签字及加密
15.1使用在线版投标客户端编制投标文件
（1）投标文件要求盖章的，一般使用电子签章，也可提供加盖公章的PDF扫描件。投标文件要求签字的，一般使用电子签章（方章或签名章），也可提供签字或实体印章（方章或签名章）的PDF扫描件。
2.9“物资服务招投标系统”是指军队指定的开展电子化采购活动的信息平台、配套系统和投标客户端的统称。
"""
ARMY_NO_CA = ARMY_BODY + (
    "2.投标文件编制工具软件名称及版本：福易采3.0投标文件制作工具。"
    "投标文件编制和加密要求：本项目设置不需要CA数字证书，投标人需在编制投标文件时上传纸质盖章扫描件。"
)
ARMY_SUSPENDED = ARMY_BODY + "（2）投标文件编制完成后，投标供应商应当按照投标客户端程序要求，只对投标文件进行密码加密，暂不进行电子签章。"
ARMY_REQUIRED = ARMY_BODY + "15.2使用离线版投标客户端编制投标文件，按专用文件要求对投标文件内容进行电子签章，并对投标文件进行密码加密。"
# 纸质装订 + 鲜章（生产一份陕西招标文件的形态：全篇只有一个「加盖电子印章」、没有任何流程线索）
PAPER_FRESH_SEAL = (
    "投标文件一律采用书籍（胶装）方式装订。投标文件共五份，其中正本一份，副本二份。"
    "正本须按规定和要求进行签字(或盖章），并逐页加盖公章（鲜章），副本可以是正本的复印件，"
    "电子文件与正本保持一致（电子文件为签字盖章的PDF格式及WORD版格式），具有同等法律效力。"
    "4.3.2投标人修改或撤回已递交投标文件的通知，应按照本章第3.7.3项的要求加盖电子印章。"
)
# 有客户端、有逐页加盖公章，但没有电子签章字样（生产一份河北招标文件的签章条款去掉 CA 电子公章那半句）
PAPER_WITH_CLIENT = (
    "工程量清单应逐页加盖投标人公章。在线递交电子投标文件前，投标人应当使用投标客户端及CA为投标文件加密。"
    "投标人应当在指定位置签字签章齐全后以彩色扫描件的方式上传。"
)
NO_PAGE_BY_PAGE = (
    "| 3.6.3 | 签字或盖章要求 | 1.按照投标文件格式，采用企业、法定代表人电子签章及数字证书电子签名。"
    "注：在需要电子签章的地方进行电子签章，无需逐页电子签章，生成暗标环节的标书无需进行签章。"
    "2.已标价工程量清单须法定代表人逐页签字。 |"
)
DARK_BID_SCOPED = (
    "10.1.4投标文件签署：投标人应使用《投标文件编制工具》CA锁逐页加盖投标人企业电子签章。"
    "4.1投标文件的密封（加密）投标文件制作完成后，投标人应使用CA数字证书对投标文件进行文件加密，形成加密的投标文件。"
    "暗标部分不得进行电子签章，不得出现任何签名、盖章痕迹。"
)
VOLUME_SCOPED = (
    "1、电子投标文件：第一册商务投标文件（PDF格式）、第三册已标价工程量清单（XML4.0格式，不需要加盖电子签章和电子签名）、"
    "第一册商务投标文件公示版（doc或docx格式，不需要再另行加盖电子签章和电子签名）。"
    "5、电子投标文件制作及开标解密需使用CA数字证书及电子签章。"
)
PROJECT_OPT_OUT = (
    "本项目采用电子招投标，投标文件通过投标客户端加密上传。"
    "本项目投标文件不需要加盖电子签章，投标人须在签字盖章后将扫描件编入投标文件。"
)
CA_SIGN_AFTER_OPENING = (
    "四、响应文件提交截止时间：2026年11月26日11：00（北京时间）地点：请登录政采云投标客户端投标。"
    "2、供应商报价CA 签字确认：报价文件开启后将开启签字时段，供应商须在20分钟内完成报价确认。"
)
TENDERER_E_SEAL = (
    "供应商按照《平台操作指南》提示完成安装后，点击投标人工具箱—投标文件制作工具，选择打开下载项目磋商文件时"
    "同时下载的“项目响应文件”，即可按照磋商文件要求编制响应文件。10.1招标(采购)人提交加盖电子签章的承诺书电子件。"
)
CLARIFICATION_E_SEAL = (
    "点击投标人工具箱—投标文件制作工具，即可按照磋商文件要求编制响应文件。"
    "(三) 澄清、说明需要上传交易系统的文件，必须是 PDF 格式并且加盖有供应商电子签章。"
)


# ------------------------------------------------------------------ 招标文件判定


def _squash(text: str) -> str:
    return "".join(text.split())


def test_platform_seal_clauses_are_detected():
    clause = es.is_e_seal_process_tender(SHANGCHENG)
    assert clause and "CA密钥签章和加密" in _squash(clause)
    clause = es.is_e_seal_process_tender(JINZHOU)
    # 摘录取离流程线索最近的签章字样：是「逐页加盖电子签章」那句，不是澄清问题那行的「经CA签章」
    assert clause and "逐页加盖电子签章" in _squash(clause)
    assert es.is_e_seal_process_tender(ARMY_REQUIRED) is not None


def test_paper_tender_is_not_detected():
    assert es.is_e_seal_process_tender(PAPER) is None
    assert es.is_e_seal_process_tender(PAPER_FRESH_SEAL) is None          # 「逐页加盖公章（鲜章）」不是线索
    assert es.is_e_seal_process_tender(PAPER_WITH_CLIENT) is None
    assert es.is_e_seal_process_tender("") is None


def test_contract_e_signing_is_not_a_bid_sealing_process():
    assert es.is_e_seal_process_tender(CONTRACT_E_SIGN) is None


def test_e_seal_as_optional_alternative_or_ca_registration_only_is_not_detected():
    assert es.is_e_seal_process_tender("投标文件应加盖单位公章（或电子印章），否则视为无效。") is None
    assert es.is_e_seal_process_tender("请投标人提前申领CA数字证书及电子签章，以免影响投标。") is None
    # 流程线索在、但全文没有电子签章字样
    assert es.is_e_seal_process_tender("投标文件须使用投标文件制作工具制作并加密后上传。") is None


def test_project_level_opt_out_beats_generic_body_and_scattered_mentions():
    assert es.is_e_seal_process_tender(ARMY_NO_CA) is None              # 不需要 CA 数字证书 + 上传纸质盖章扫描件
    assert es.is_e_seal_process_tender(ARMY_SUSPENDED) is None          # 只加密、暂不进行电子签章
    assert es.is_e_seal_process_tender(PROJECT_OPT_OUT) is None         # 本项目投标文件不需要加盖电子签章


def test_scoped_or_page_level_negation_does_not_opt_out():
    assert es.is_e_seal_process_tender(NO_PAGE_BY_PAGE) is not None     # 「无需逐页电子签章」否定的是逐页
    assert es.is_e_seal_process_tender(DARK_BID_SCOPED) is not None     # 暗标部分不得进行电子签章
    assert es.is_e_seal_process_tender(VOLUME_SCOPED) is not None       # XML / 公示版不需要加盖


def test_e_seal_about_other_documents_or_mere_ca_signature_is_not_a_cue():
    assert es.is_e_seal_process_tender(CA_SIGN_AFTER_OPENING) is None   # 「CA 签字确认」是开标后的动作
    assert es.is_e_seal_process_tender(TENDERER_E_SEAL) is None         # 招标人自己提交的电子签章文件
    assert es.is_e_seal_process_tender(CLARIFICATION_E_SEAL) is None    # 澄清说明文件的电子签章


def test_load_tender_text_joins_docs_and_skips_unreadable(tmp_path):
    (tmp_path / "a_parsed.md").write_text(SHANGCHENG, encoding="utf-8")
    (tmp_path / "b_parsed.md").write_text(PAPER, encoding="utf-8")
    docs = [("d1", "a", str(tmp_path / "a_parsed.md")), ("d2", "b", str(tmp_path / "b_parsed.md")),
            ("d3", "c", str(tmp_path / "missing.md")), ("d4", "d", None)]
    clause = es.find_e_seal_clause(docs)
    assert clause and "CA密钥签章和加密" in _squash(clause)
    assert es.find_e_seal_clause([("d2", "b", str(tmp_path / "b_parsed.md"))]) is None
    assert es.find_e_seal_clause([]) is None


def test_platform_seals_in_tool_calls_mean_the_bid_is_already_sealed():
    plain = [{"name": "understand_image", "arguments": {"image_source": "u/p/bid_images/page_6_img_1.png"}, "result": "文字"}]
    assert es.bid_has_platform_seals(plain) is False
    assert es.bid_has_platform_seals([]) is False
    assert es.bid_has_platform_seals([{"arguments": object()}]) is False
    annot_image = [{"name": "get_section_images", "arguments": {"section": "落款"},
                    "result": "page_6_annot_1.png, page_6_img_1.png"}]
    annot_text = [{"name": "doc_search", "arguments": {"query": "公章"},
                   "result": "【PDF签章注释】政采云 /Subtype /GoldGrid:AddSeal｜压在「投标人（盖章）：」1行文字上"}]
    assert es.bid_has_platform_seals(annot_image) is True
    assert es.bid_has_platform_seals(annot_text) is True


# ------------------------------------------------------------------ 守卫分档


def _row(rule: str, title: str, severity: str = "critical", **extra) -> dict:
    row = {
        "key": f"{rule}-01-01", "rule_code": rule, "title": title, "problem": title + "。",
        "severity": severity, "severity_source": "table", "severity_table_keyword": "未加盖",
        "rejection_related": rule == "E001", "needs_confirmation": False, "confirm_reason": None,
    }
    row.update(extra)
    return row


SEAL_TITLES = [
    "投标函未加盖投标人公章",                        # 生产 c08d1a37 E001-01-01
    "响应函签字盖章仅提供签字一项",                  # 生产 0b776e0e E001-03-02
    "7份承诺函落款均无单位电子签章",                 # 生产 0b776e0e E001-03-06
    "法定代表人身份证明落款签字盖章双项缺失",        # 生产 0b776e0e E001-03-04
    "封面落款处签章遗漏",                            # 生产 0b776e0e E001-03-01
    "商务文件投标函仅签字未加盖公章",                # 生产 c08d1a37 E001-03-01
]
SIGNATURE_TITLES = [
    "授权委托书签字栏空白",
    "授权委托书两处签字栏仅一张签名图片",            # 生产 0b776e0e E001-02-02
    "缺少法定代表人签字",
    "投标函落款处无手写签名",
]


def test_guard_demotes_unit_seal_rows_and_flags_signature_rows():
    rows = [_row("E001", title) for title in SEAL_TITLES]
    rows += [_row("E001", title) for title in SIGNATURE_TITLES]
    rows += [
        _row("E001", "法定代表人身份证明未签字", severity="major"),
        _row("E001", "公章中的投标人名称与投标文件中填写的不一致"),               # 真缺陷：不动
        _row("E001", "响应函法定代表人签字处未用CA电子签章", severity="major"),    # 签字形式问题：留给原有判定
        _row("E001", "加盖了合同章而非投标人公章"),
        _row("E001", "投标人名称空白"),                                          # 不是签章问题
        _row("B001", "业绩合同关键页未加盖投标人公章"),                          # 别的规则：不动
        _row("E001", "投标函未加盖投标人公章", severity="minor"),               # 已是一般问题：只打标
        dict(_row("E001", "投标函未加盖投标人公章"), hint="precheck"),          # 提示性行：不动
    ]
    handled = es.apply_e_seal_process_guard(rows, "将文件逐页加盖电子签章，使用CA加密后生成.etnd格式")
    seals = [row for row in handled if row["e_seal_kind"] == "seal"]
    signatures = [row for row in handled if row["e_seal_kind"] == "signature"]

    assert len(seals) == len(SEAL_TITLES)
    for row in seals:
        assert row["severity"] == "minor" and row["severity_source"] == "e_seal_process"
        assert row["rejection_related"] is False and row["needs_confirmation"] is False
        assert row["confirm_reason"] is None and row["severity_inherited"] is False
        assert "电子平台" in row["fix"]
    assert seals[0]["severity_before_e_seal"] == "critical"

    assert len(signatures) == len(SIGNATURE_TITLES) + 1
    for row in signatures:
        assert row["severity"] == "major"
        assert row["needs_confirmation"] is True and "委托代理人" in row["confirm_reason"]
        assert row["rejection_related"] is False and "手写" in row["fix"]
    assert signatures[0]["severity_before_e_seal"] == "critical" and signatures[0]["severity_source"] == "e_seal_process"
    # 本来就是 major 的签字行：等级不动，只标待确认
    assert "severity_before_e_seal" not in signatures[-1] and signatures[-1]["severity_source"] == "table"

    untouched = [row for row in rows[len(SEAL_TITLES) + len(SIGNATURE_TITLES): -2] if row not in signatures]
    assert [(row["severity"], row["rejection_related"]) for row in untouched] == [
        ("critical", True), ("major", True), ("critical", True), ("critical", True), ("critical", False),
    ]
    assert all(not row.get("e_seal_process") for row in untouched)
    assert rows[-2]["e_seal_process"] is True and rows[-2]["severity"] == "minor"
    assert rows[-1].get("e_seal_process") is None

    note = es.e_seal_note("将文件逐页加盖电子签章", handled)
    assert f"{len(SEAL_TITLES)} 条「未盖章」类结论已按一般问题列出" in note
    assert f"{len(SIGNATURE_TITLES) + 1} 条「未签字 / 签字栏空白」类结论改为待确认" in note
    assert "逐页加盖电子签章" in note and "请对照招标文件签章条款核实" in note


# ------------------------------------------------------------------ 汇总层接线


def _e001_context(tmp_path, tender_text, *, tool_calls=None, with_tender=True):
    tender = tmp_path / "tender_parsed.md"
    tender.write_text(tender_text, encoding="utf-8")
    todos = [SimpleNamespace(id="t1", rule_doc_name="E001 签字盖章检查.md",
                             rule_doc_path="docs/rules/E001 签字盖章检查.md", result=None)]
    explanations = [
        ("投标人公章检查", "critical", "第3页投标函落款处未加盖投标人公章。"),
        ("法定代表人或委托代理人签字检查", "critical", "第5页授权委托书签字栏空白。"),
        ("投标人公章检查", "major", "第9页公章模糊不清，无法辨认投标人名称。"),
    ]
    findings = [
        SimpleNamespace(
            rule_doc_name="E001 签字盖章检查.md", check_item_name=item, severity=severity,
            is_compliant=False, explanation=text, suggestion="补盖单位公章。", bid_content="",
            tender_requirement="", location="",
        )
        for item, severity, text in explanations
    ]
    ctx = ConsolidationContext(
        task_id="task-e-seal",
        todos=todos,
        findings=findings,
        options=ConsolidationOptions(consolidation_enabled=False, grouping_enabled=False, score_table_enabled=False),
        tender_docs=[("d1", "招标文件", str(tender))] if with_tender else [],
        tool_calls_by_rule={"E001": tool_calls} if tool_calls else {},
    )
    return ctx


def _seal_rows(ctx):
    return {row["title"]: row for row in ctx.rows}


def test_stage1_demotes_seal_rows_and_flags_signature_rows_on_a_draft(tmp_path):
    ctx = _e001_context(tmp_path, JINZHOU)
    asyncio.run(run_stage1(ctx))

    rows = _seal_rows(ctx)
    seal = next(row for row in rows.values() if "未加盖" in row["title"])
    signature = next(row for row in rows.values() if "空白" in row["title"])
    assert seal["severity"] == "minor" and seal["severity_source"] == "e_seal_process"
    assert seal["rejection_related"] is False and seal["needs_confirmation"] is False
    assert signature["severity"] == "major" and signature["needs_confirmation"] is True
    assert signature["rejection_related"] is False and "委托代理人" in signature["confirm_reason"]
    blurred = next(row for row in rows.values() if "模糊" in row["title"])
    assert blurred.get("e_seal_process") is not True
    assert ctx.stats["e_seal_process"] == 1 and ctx.stats["e_seal_signature"] == 1
    assert rejection_level_from_items(ctx.rows)[0] != "高"
    assert any("平台加盖电子签章" in note and "1 条「未盖章」类结论已按一般问题列出" in note
               and "1 条「未签字 / 签字栏空白」类结论改为待确认" in note for note in ctx.degraded)

    report = {"risk_sections": {"critical": []}, "score_items": []}
    checklist = finish(ctx, report)
    assert checklist["stats"]["e_seal_process"] == 1 and checklist["stats"]["e_seal_signature"] == 1
    assert "e_seal=1/sig=1" in log_line(ctx, checklist)
    assert any("平台加盖电子签章" in note for note in checklist.get("degraded") or [])


def test_stage1_keeps_severities_when_the_bid_already_has_seals(tmp_path):
    seal_detected = [{
        "name": "understand_image",
        "arguments": {"image_source": "u/p/_drafts/bid/投标文件_20261220111111_images/page_6_img_1.png"},
        "result": "文字内容\n【印章检测】共检出 1 个印章\n章面文字「某某建设有限公司」",
    }]
    annot_seen = [{
        "name": "doc_search",
        "arguments": {"query": "投标人（盖章）"},
        "result": "…投标人（盖章）：某某公司\n【PDF签章注释】/Subtype /GoldGrid:AddSeal｜压在「投标人（盖章）：」1行文字上",
    }]
    for calls in (seal_detected, annot_seen):
        ctx = _e001_context(tmp_path, JINZHOU, tool_calls=calls)
        asyncio.run(run_stage1(ctx))

        assert "e_seal_process" not in ctx.stats and "e_seal_signature" not in ctx.stats
        assert not any(row.get("e_seal_process") for row in ctx.rows)


def test_stage1_keeps_severities_for_paper_tenders_and_without_tender_text(tmp_path):
    for tender_text, with_tender in ((PAPER, True), (ARMY_NO_CA, True), (JINZHOU, False)):
        ctx = _e001_context(tmp_path, tender_text, with_tender=with_tender)
        asyncio.run(run_stage1(ctx))
        assert "e_seal_process" not in ctx.stats
        assert not any(row.get("e_seal_process") for row in ctx.rows)
