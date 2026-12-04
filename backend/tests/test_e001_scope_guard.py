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


def test_filter_keeps_doc37_rows_mixing_seal_with_substantive_defects():
    """37 号文档两条线上残余误删 + 生产语料回放审出的「实质缺陷 + 未签章」混合行：全部必须保留.

    样本均照录自生产清单行（原子化行，origin 为 rule_split / atomic）。
    """
    must_keep = [
        # 37 号 2.1：266a65fd / D001-03-05 / critical。「无验收结论、无签字页」曾被读成「无签字」，
        # 句中的「实为施工合同页 / 非竣工验收文件 / 未载明」都不在保护词里
        {
            "rule_code": "D001", "origin": "rule_split",
            "title": "第 269—270 页处，\"竣工验收材料\"下第 269 页实为施工合同页（3.2 项目经理条款，项目经理杨景龙），非竣工验收文件；",
            "problem": (
                "第 269—270 页处，\"竣工验收材料\"下第 269 页实为施工合同页（3.2 项目经理条款，项目经理杨景龙），"
                "非竣工验收文件；第 270 页仅为《单位（子单位）竣工验收报告》封面（验收 2025-8-7），"
                "无验收结论、无签字页，亦未载明施工单位名称。"
            ),
        },
        # 37 号 2.2：899239c5 / D001-03-03 / major。「…未见提供；签署页甲方印章…」剥离「签署页」后，
        # 「未见…印章」曾跨分号把上一分句的「未见提供」和下一分句的「甲方印章」拼成一个匹配
        {
            "rule_code": "D001", "origin": "rule_split",
            "title": "业绩6合同扫描件不完整：第569—570页业绩6仅提供2页（首页含承包内容、期限、月承包费21800元；",
            "problem": (
                "业绩6合同扫描件不完整：第569—570页业绩6仅提供2页（首页含承包内容、期限、月承包费21800元；"
                "末页含签字落款），中间条款页与合同附件（如人员配置、菜单约定等）未见提供；"
                "签署页甲方印章字迹模糊无法辨认单位全称，签署日期处的年份手写痕迹亦有遮盖。"
            ),
        },
        # 928db4c0 / D001-03-02：截图缺查询网址 + 盖章无法确认
        {
            "rule_code": "D001", "origin": "rule_split",
            "title": "网站截图未见查询网址、盖章无法确认",
            "problem": "三项业绩网站截图页面未显示浏览器地址栏查询网址，且图片识别工具未返回印章检测结果，无法确认是否已加盖查询主体单位公章。",
        },
        # bb4681f5 / A009-04-05：三项待确认里只有一项是签章
        {
            "rule_code": "A009", "origin": "rule_split",
            "title": "三项待确认事项须以平台及备案核实",
            "problem": "电子签章有效性、投标保函备案、电子响应文件上传解密三项须以政采云平台记录及代理机构备案情况最终核实；若电子签章缺失，按须知 16.3 及 1.3 第 8）项将直接构成无效投标。",
        },
        # 8dbcae8a / D002-04-03：缺的是证书自带的发证机关名称 / 发证机构印章，不是投标人签章
        {
            "rule_code": "D002", "origin": "rule_split",
            "title": "王少凯、宋少云两人职称证书扫描件未显示发证机关名称/发证机构印章，无法确认\"由人社部门或其备案的机构颁发或认可\"",
            "problem": "王少凯、宋少云两人职称证书扫描件未显示发证机关名称/发证机构印章，无法确认\"由人社部门或其备案的机构颁发或认可\"，存在不予计分风险。image_53.jpeg 仅见\"评委会 08S1、评审时间 2016.11.12\"，无发证单位、无印章。",
        },
        # 4cdb7200 / B001-05-02：许可证年度报告公示栏未填写
        {
            "rule_code": "B001", "origin": "rule_split",
            "title": "人力资源服务许可证年度报告公示栏未见填写盖章",
            "problem": "人力资源服务许可证正本、副本\"年度报告公示记录（盖章有效）\"各年度栏位识别结果为空，未见年度报告公示的填写与盖章痕迹；因图片分辨率及印章识别局限，判定为无法确认，待人工核验原文档。",
        },
        # d8839689 / D001-03-04、D001-04-03：业绩合同缺签章页与签订时间（关键信息不可见）
        {
            "rule_code": "D001", "origin": "rule_split",
            "title": "业绩4未见签章页与签订日期",
            "problem": "已提供的27页中无双方盖章页及签约日期页。",
        },
        {
            "rule_code": "D001", "origin": "rule_split",
            "title": "业绩3、业绩4签订时间不可见",
            "problem": "业绩3甲乙双方签约日期空白、业绩4未见签章页及签订日期，\"签订时间清晰可见\"无法满足。",
        },
        # 5695a3f6 / C001-03-05：缺的是承诺函实体文件
        {
            "rule_code": "C001", "origin": "rule_split",
            "title": "队伍保障承诺函未盖章缺失",
            "problem": "仅正文文字承诺“将提供”，无盖有投标人公章的《人员流失率承诺函》《人员应急补充承诺函》实体文件。",
        },
        # 4f7128ec / D003-05-03：团队证明材料大面积缺失，末尾顺带一句人员表未盖章
        {
            "rule_code": "D003", "origin": "rule_split",
            "title": "得分项要素——技术部分\"课程开发计划和实施方案\"10 分中的\"人员配备\"要素（不单独计分）。",
            "problem": "但团队成员证明材料大面积缺失（9 人仅 4 人附毕业证）、人员表未盖章签字，属于响应文件不完整与形式缺陷，评审中存在被认定为\"未实质性响应磋商文件\"的风险。",
        },
        # 4f7128ec / A009-03-06：递交份数、密封、封口盖章多项待确认
        {
            "rule_code": "A009", "origin": "rule_split",
            "title": "递交份数、密封封条、封口盖章等无法由电子文档核验",
            "problem": "前附表3.6.4/3.6.5的递交份数（样片1份、正本1份、副本2份）、密封加贴封条、封套封口加盖公章等要求，电子文档无法核验。",
        },
        # 78cfa77e / D001-03-01：合同扫描件缺签署页，时间范围无法核验
        {
            "rule_code": "D001", "origin": "rule_split",
            "title": "第2项合同扫描件缺少签署页",
            "problem": "第2项合同扫描件为封面加第1至第12页，第12页为“（以下无正文）”，未见双方签字盖章及签订日期签署栏，无法核验是否满足时间范围。",
        },
    ]
    for row in must_keep:
        assert is_pure_seal_signature_row(row) is False, f"unexpectedly filtered: {row['title']}"


def test_filter_keeps_check_item_rows_mixing_seal_with_other_defects():
    """P0 行（origin=check_item，problem 是整段检查说明）首句讲签章、后面的编号项讲别的缺陷：保留.

    每条都是生产 review_results 原文；基线（212482e）上全部被 is_pure_seal_signature_row 判成纯签章。
    """
    must_keep = [
        # f23bbea2 / A001：执照复印件未盖公章 + 信用查询截图时点早于投标截止日
        {
            "rule_code": "A001", "origin": "check_item",
            "title": "1. 第 13 页营业执照复印件、第 41 页食品药品生产经营许可证复印件未加盖投标人单位公章",
            "problem": (
                "1. **第 13 页营业执照复印件、第 41 页食品药品生产经营许可证复印件未加盖投标人单位公章。** "
                "上述两页均仅有证件图像本身，图片中未检出任何印章。\n"
                "2. **第 23～36 页的信用记录查询截图查询时点为 2026 年 10 月 20 日，早于投标截止当日 2026 年 10 月 23 日。**"
            ),
        },
        # 910727ba / D001：合同复印件未盖公章 + 缺少完成性佐证
        {
            "rule_code": "D001", "origin": "check_item",
            "title": "1. 合同复印件未见加盖投标人公章：第11–16页、第22–24页、第35–43页合同扫描件正文及签署页均未见投标人公章",
            "problem": (
                "1. **合同复印件未见加盖投标人公章**：第11–16页合同扫描件正文及签署页均未见投标人公章的加盖痕迹。\n"
                "2. **缺少\"已承接并完成\"的完成性佐证**：投标文件仅提供合同，未提供验收单、结算单、发票或用户评价函等可证明\"已完成\"的材料。"
            ),
        },
        # 04978feb / A009：承诺书是空白模板，且未逐项响应否决情形
        {
            "rule_code": "A009", "origin": "check_item",
            "title": "1. 投标文件提供的「投标人承诺书」（s6）为未经填写的空白模板：无投标人名称、未加盖投标人单位公章",
            "problem": (
                "1. 投标文件提供的「投标人承诺书」为未经填写的空白模板：无投标人名称、未加盖投标人单位公章、无法定代表人或委托代理人签字（或盖章）、无日期。\n"
                "2. 该承诺书未对第三章3.3集中列出的否决情形逐项作出明确响应，响应内容不完整。"
            ),
        },
        # 74d03afc / A009：清单本体缺失，括号里顺带一句未盖执业印章
        {
            "rule_code": "A009", "origin": "check_item",
            "title": "不符合项3-1：已标价工程量清单未加盖注册造价工程师执业印章并签字（且清单本体缺失）",
            "problem": "不符合项3-1：已标价工程量清单未加盖注册造价工程师执业印章并签字（且清单本体缺失）",
        },
        # 4ca95f2a / A001：封面的供应商名称与签字盖章栏一起空白
        {
            "rule_code": "A001", "origin": "check_item",
            "title": "不符合项1：封面供应商名称与法定代表人签字盖章栏空白",
            "problem": "封面（第1页）仅填写项目名称、项目编号，\"供应商名称（公章）：\"栏无任何文字与印章，\"法定代表人（或委托代理人）（签字或盖章）：\"栏空白。",
        },
    ]
    for row in must_keep:
        assert is_pure_seal_signature_row(row) is False, f"unexpectedly filtered: {row['title']}"


def test_filter_catches_pure_seal_check_item_rows_and_new_predicates():
    """通篇签章的 P0 行（逐行都有谓语）与几种此前漏拦的纯签章表述：仍然删除."""
    must_filter = [
        # 518d0927 / B001：两行都是未盖公章
        {
            "rule_code": "B001", "origin": "check_item",
            "title": "不符合项 1：《供应商资格承诺函》未加盖公章",
            "problem": (
                "- 不符合项 1：《供应商资格承诺函》未加盖公章。投标文件仅以文字打印单位名称，无法证明已加盖公章。\n"
                "- 不符合项 2：《中小企业声明函》未加盖公章。投标文件未见声明函公章图像或扫描件。"
            ),
        },
        # e05942c4 / A005：三行都是签字栏空白 / 未盖公章
        {
            "rule_code": "A005", "origin": "check_item",
            "title": "附件3-3《单位负责人授权书》“单位负责人签字或盖章”栏空白，未见签字或盖章痕迹",
            "problem": (
                "1. 附件3-3《单位负责人授权书》“单位负责人签字或盖章”栏空白，未见签字或盖章痕迹。\n"
                "2. 附件3-3《单位负责人授权书》“供应商代表签字”栏空白，未见签字痕迹。\n"
                "3. 附件3-3授权方“供应商：福建弘韵文化集团有限公司（全称并加盖单位公章）”处未加盖单位公章。"
            ),
        },
        # 原子化行的几种纯签章表述
        {
            "rule_code": "A004",
            "title": "资格预审申请函第3页落款签章无法核实",
            "problem": "第3页资格预审申请函落款仅有打印文本\"申请人：伊犁拓宁建设工程有限公司（盖章）\"，页面内无印章图像、无签字图像，无法确认是否已加盖单位公章。",
        },
        {"rule_code": "B001", "title": "报价单法定代表人签字或盖章处空白", "problem": "第1页报价单落款\"法定代表人(签字或盖章)\"处为空白，未签字亦未盖章。"},
        {"rule_code": "A004", "title": "响应函落款未检出投标人公章", "problem": "响应函落款“供应商名称（公章）”处仅保留模板括号文字“（公章）”，该页正文未检出任何印章图片。"},
        {"rule_code": "A005", "title": "法定代表人身份证明落款未盖单位公章", "problem": "第五章法定代表人身份证明落款处未盖单位公章。"},
        {"rule_code": "A009", "title": "授权委托书签名盖章栏为空无签章图像", "problem": "法定代表人授权委托书签名栏与盖章栏为空，页面仅插入4张证件图，无公章或签章图像。"},
        {"rule_code": "C001", "title": "价格文件电子签章有效性无法核验", "problem": "价格文件响应函及价格表页无签章载体，\"（盖章）\"为打印字样，电子签章有效性无法在提交文件中核验。"},
    ]
    for row in must_filter:
        assert is_pure_seal_signature_row(row) is True, f"expected filtered: {row['title']}"


def test_seal_predicate_does_not_bridge_clause_punctuation_or_page_nouns():
    """谓语不跨句读、不把「签字页」读成「签字」；37 号两条样本各有独立的一层保护兜住."""
    from backend.services.review_consolidation.pipeline import (
        _SEAL_CONTEXT_STRIP_RE,
        _SEAL_PREDICATE_RE,
        _SUBSTANTIVE_ISSUE_RE,
    )

    def predicate(text):
        return _SEAL_PREDICATE_RE.search(_SEAL_CONTEXT_STRIP_RE.sub("", text))

    def substantive(text):
        return _SUBSTANTIVE_ISSUE_RE.search(_SEAL_CONTEXT_STRIP_RE.sub("", text))

    # 37 号 2.2：旧正则把上一分句的「未见提供」和下一分句的「甲方印章」拼成「未见提供；甲方印章」；
    # 现在任何谓语匹配都不跨句读（这句剩下的命中是同一分句内的「印章字迹模糊无法辨认」，属签章谓语本身）
    text = _SEAL_CONTEXT_STRIP_RE.sub("", "中间条款页与合同附件未见提供；甲方印章字迹模糊无法辨认单位全称")
    hits = [m.group(0) for m in _SEAL_PREDICATE_RE.finditer(text)]
    assert "未见提供；甲方印章" not in hits
    assert all(not set("，。；、！？：") & set(h) for h in hits)
    assert predicate("中间条款页与合同附件未见提供；甲方印章处字迹清楚") is None
    assert predicate("中间条款页与合同附件未见提供，甲方印章处字迹清楚") is None
    # 不跨标点时「未见…印章」仍然命中
    assert predicate("第 43、44 页复印件未见投标人公章") is not None
    assert predicate("全部业绩复印件加盖公章情况无法确认") is not None
    # 37 号 2.1：「无签字页」是材料页缺失，不是「无签字」
    assert predicate("无验收结论、无签字页，亦未载明施工单位名称") is None
    assert predicate("竣工验收报告无签字，亦未盖章") is not None
    # 实质词独立兜住两条样本（即便标题被写成签章问题）
    assert substantive("第 269 页实为施工合同页，非竣工验收文件；无验收结论、无签字页，亦未载明施工单位名称") is not None
    assert substantive("业绩6合同扫描件不完整：业绩6仅提供2页，中间条款页未见提供；签署页甲方印章字迹模糊无法辨认，签署日期处有遮盖") is not None


def test_filter_requires_seal_predicate_in_title():
    """标题在讲别的缺陷、正文顺带提一句没盖章的，是混合行，不删；标题讲签章才进入后续判定."""
    row = {
        "rule_code": "A001",
        "title": "投标人基本情况表所有要求填写的文字信息项全部空缺",
        "problem": "投标人基本情况表所有要求填写的文字信息项全部空缺，落款处亦未加盖单位公章。",
    }
    assert is_pure_seal_signature_row(row) is False

    row["title"] = ""
    row["problem"] = "第4页投标函未加盖单位公章。"
    assert is_pure_seal_signature_row(row) is False

    # 原子化行只看标题与实质词，不要求正文逐行都有谓语（正文常引用招标要求原文）
    row = {
        "rule_code": "A009", "origin": "rule_split",
        "title": "投标函未加盖投标人公章",
        "problem": "否决项要求：所有文件须加盖单位公章。\n响应情况：落款处未检出印章。",
    }
    assert is_pure_seal_signature_row(row) is True
    # 同样的正文换成 P0 行（整段检查说明）：第一行没有谓语，保留
    row["origin"] = "check_item"
    assert is_pure_seal_signature_row(row) is False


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
    assert row["needs_confirmation"] is True
    assert row["severity"] == "critical"        # 表外：等级保留并待确认（2026-12-04 起不再降成 major）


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
