# -*- coding: utf-8 -*-
"""existing 口径模板中性化 + 指令元话语机检（33 号 §1.4）——纯逻辑测试，不连库/Redis。

生产事故（32 号 §5.2，向导 08ebf7ed 施工图设计标）：existing 口径模板写死「本系统已实现」，
21 章 30 处病句，其中两处把编写指令原文写进标书。本文件覆盖：
- 口径卡 notes 与统一称谓一致（self_reference=「我公司」而 notes 写「以『我方』指代」）；
- existing 句主语取口径卡统一称谓，不再出现「本系统已实现」；
- 机检 ai_instruction_leak：旧版正文病句全部报出、中性正文 0 误报、软件标里的「本系统」不报；
- 「软件标」判定用生产 49 个向导的真实招标文件名校准。
"""
from __future__ import annotations

import pytest

from backend.agent import bid_wizard_agent as wiz
from backend.agent.bid_doc_checks import (
    draft_checks,
    subject_is_software_bid,
)

# ------------------------------------------------------------------ 口径卡 notes 与称谓一致


def test_notes_reference_is_rewritten_to_self_reference():
    card = wiz.normalize_style_card({"self_reference": "我公司", "notes": "统一以『我方』指代投标人"})
    assert card["self_reference"] == "我公司"
    assert card["notes"] == "统一以『我公司』指代投标人"


@pytest.mark.parametrize(
    "notes",
    [
        "统一以『我方』指代投标人",
        "统一以「我方」指代投标人",
        "全文以“我方”自称",
        "使用「我司」简称",
        "用「本公司」称呼",
        "以 我方 来指代",
    ],
)
def test_notes_reference_variants_all_aligned(notes):
    card = wiz.normalize_style_card({"self_reference": "我公司", "notes": notes})
    for other in ("我司", "我方", "本公司"):
        assert other not in card["notes"], (notes, card["notes"])
    assert "我公司" in card["notes"]


def test_notes_without_reference_wording_untouched():
    # 只改写「以『X』指代」句式；其它文字（哪怕含别的称谓）一律不碰
    notes = "工期按 90 日历天；质量目标合格；验收按招标文件第 8 章执行"
    assert wiz.normalize_style_card({"self_reference": "我公司", "notes": notes})["notes"] == notes
    # 已经一致的 notes 原样返回
    same = "统一以「我方」指代"
    assert wiz.normalize_style_card({"self_reference": "我方", "notes": same})["notes"] == same


def test_notes_alignment_is_idempotent_and_survives_roundtrip():
    raw = {"self_reference": "我司", "notes": "以『我公司』指代；以「我方」自称"}
    once = wiz.normalize_style_card(raw)["notes"]
    twice = wiz.normalize_style_card({"self_reference": "我司", "notes": once})["notes"]
    assert once == twice == "以『我司』指代；以「我司」自称"


# ------------------------------------------------------------------ existing 句主语


def _capability(stance: str = "existing", **overrides) -> list[dict]:
    entry = {
        "title": "道路工程设计",
        "requirement": "新建约 2576.35m 道路的路基路面结构设计",
        "stance": stance,
        "evidence": "施工图设计成果.pdf#12",
        "confirmed": True,
    }
    entry.update(overrides)
    return [entry]


@pytest.mark.parametrize("self_reference", ["我公司", "我方", "我司", "本公司"])
def test_existing_line_uses_self_reference_as_subject(self_reference):
    line = wiz.build_capability_lines(_capability(), self_reference=self_reference)[0]
    assert f"表述为「{self_reference}已具备该项能力/已有相应成果」" in line
    assert "本系统已实现" not in line
    assert "依据素材「施工图设计成果.pdf#12」" in line
    assert "不得用「本系统」指代投标人" in line


def test_existing_line_without_style_card_falls_back_to_neutral_subject():
    line = wiz.build_capability_lines(_capability())[0]
    assert "表述为「我方已具备该项能力/已有相应成果」" in line
    # 非法称谓同样回退中性「我方」
    assert "「我方已具备" in wiz.build_capability_lines(_capability(), self_reference="乱写")[0]


def test_resolve_self_reference():
    assert wiz.resolve_self_reference("我公司") == "我公司"
    assert wiz.resolve_self_reference("") == "我方"
    assert wiz.resolve_self_reference(None) == "我方"
    assert wiz.resolve_self_reference("本系统") == "我方"


def test_build_and_confirm_lines_unchanged():
    build = wiz.build_capability_lines(_capability("build"))[0]
    confirm = wiz.build_capability_lines(_capability("confirm"))[0]
    assert "表述为「本项目建设内容」" in build
    assert "用（请补充）占位，严禁虚构" in confirm
    assert "本系统" not in build and "本系统" not in confirm


def test_requirements_text_injects_style_card_self_reference():
    # 08ebf7ed 同型：self_reference=「我公司」；下游 prompt 里 existing 句主语必须是「我公司」
    requirements = {
        "style_card": {"self_reference": "我公司"},
        "capability_map": _capability(),
    }
    text = wiz.build_requirements_text(requirements)
    assert "表述为「我公司已具备该项能力/已有相应成果」" in text
    assert "「本系统已实现」" not in text
    # 无口径卡 → 中性「我方」
    bare = wiz.build_requirements_text({"capability_map": _capability()})
    assert "「我方已具备该项能力" in bare


def test_unconfirmed_capability_not_injected_and_bad_input():
    assert wiz.build_capability_lines(_capability(confirmed=False)) == []
    assert wiz.build_capability_lines(None) == []
    assert wiz.build_capability_lines("bad") == []


# ------------------------------------------------------------------ 「软件标」判定（真实招标文件名校准）


@pytest.mark.parametrize(
    "name",
    [
        "2026年河南省信息咨询设计研究有限公司AI辅助投标系统建设采购项目",
        "联通云招[2026]31号-2026年中国联通云南省分公司IP网流量分析平台建设项目",
        "2026年河南省信息咨询设计研究有限公司主要工作软件采购项目（第二次）",
    ],
)
def test_real_software_bid_names_detected(name):
    assert subject_is_software_bid({"basic": {"project_name": name}, "tender_requirements": []}) is True


@pytest.mark.parametrize(
    "name",
    [
        "施工图设计服务",  # 08ebf7ed 的事故向导类型
        "西安市雁塔区城市皇冠小区电梯更新改造项目",
        "丹东某单位10号楼外墙改造项目",
        "中国烟草总公司陕西省公司职工食堂食材采购项目",
        "国网天津市电力公司2026年第四次工程及服务框架协议公开招标采购_施工",
        "精河项目裂缝处理工程",
        "兵团水电集团钢结构事业部和田玉龙喀什（施工3标）项目-涂料、挤塑板",
        "蛟河2024高标准项目决算审计",
        "云南林业职业技术学院采购2027至2029年度金殿石林校区物业综合服务",
        "2027-2028输变电工程地基及桩基检测服务框架招标",
        "赤峰市医院医疗设备采购项目（医用温控仪、多参数生命体征监测仪）",
        "石嘴山市第一小学智慧作业批阅机采购项目",  # 含「智慧」但是硬件采购
        "中煤华晋集团有限公司王家岭矿工业广场重要建筑物及边坡沉降自动化监测服务",  # 含「自动化」但是设备+服务
    ],
)
def test_real_non_software_bid_names_not_detected(name):
    assert subject_is_software_bid({"basic": {"project_name": name}, "tender_requirements": []}) is False


def test_system_word_in_requirements_does_not_make_it_software():
    """施工标的需求要点满篇「雨水系统/消防系统/通风系统」——不能据此判软件标。"""
    analysis = {
        "basic": {"project_name": "施工图设计服务"},
        "tender_requirements": ["雨水系统与污水系统完全分流", "消防系统按规范设置", "通风系统降噪"],
    }
    assert subject_is_software_bid(analysis) is False


def test_strong_marker_in_requirements_makes_it_software():
    analysis = {
        "basic": {"project_name": "招标文件正文"},
        "tender_requirements": ["建设统一的数据中台", "系统须提供开放 API 接口"],
    }
    assert subject_is_software_bid(analysis) is True


def test_unknown_when_no_usable_text():
    assert subject_is_software_bid(None) is None
    assert subject_is_software_bid("bad") is None
    assert subject_is_software_bid({}) is None
    assert subject_is_software_bid({"basic": {"project_name": ""}, "tender_requirements": ["  "]}) is None


# ------------------------------------------------------------------ ai_instruction_leak 机检

# 生产 08ebf7ed 的真实病句（复盘 C-findings §P0-2 原文）+ 按描述构造的同型句
# 两类：①指令元话语（写作指令被抄进正文，任何标的都不该出现）；②纯「本系统已实现…」
# （非软件标里的误用自称——软件标里这是正常写法，不报）
_META_SICK_SENTENCES = [
    "本章按照\"本系统已实现\"的口径，对新建约2576.35m道路的路基路面结构…作出统筹设计安排",  # 生产原文
    "我公司按\"本系统已实现\"的口径组织本章：以园区竖向和道路横断面作为控制条件",  # 生产原文
    "本方案按照\"本项目建设内容\"的口径展开",
    "本节依据口径-现有已实现的口径说明如下",
    "本部分按\"口径-待确认\"的口径逐条说明",
]
_SUBJECT_SICK_SENTENCES = [
    "本系统已实现南堡…污水管网的雨污完全分流…；上述布置规则与构造做法已固化为污水管网的标准设计",  # 生产原文
    "本系统已实现站内各环节设备参数与管网输送能力的匹配",  # 生产原文
    "本系统已实现对新建道路路基路面结构的设计",
]
_SICK_SENTENCES = _META_SICK_SENTENCES + _SUBJECT_SICK_SENTENCES


def _legacy_draft() -> list[dict]:
    """21 章 30 处的旧版正文（按复盘描述构造）：每章至少 1 处，部分章 2 处。"""
    sections: list[dict] = []
    sick_index = 0
    for chapter in range(1, 22):
        count = 2 if chapter <= 9 else 1  # 9×2 + 12×1 = 30 处
        parts = [
            "## 2.%d 设计方案\n" % chapter,
            "本项目位于南堡工业园区，设计范围包括道路、管网及附属设施。" * 3,
        ]
        for _ in range(count):
            parts.append(_SICK_SENTENCES[sick_index % len(_SICK_SENTENCES)] + "。")
            sick_index += 1
        sections.append(
            {"node_id": "2.%d" % chapter, "title": "设计方案", "content": "\n\n".join(parts)}
        )
    assert sick_index == 30
    return sections


def test_ai_instruction_leak_flags_every_legacy_sick_sentence():
    sections = _legacy_draft()
    issues = [i for i in draft_checks(sections, is_software_bid=False) if i["type"] == "ai_instruction_leak"]
    # 21 章全部报出、每章恰好一条（一章多条会灌满 30 条 error 封顶、把别的章的真 error 挤掉）
    assert [i["node_id"] for i in issues] == [s["node_id"] for s in sections]
    assert len(issues) == 21
    assert all(i["severity"] == "error" for i in issues)


def test_one_issue_per_section_even_with_multiple_hits():
    content = (
        "本章按照\"本系统已实现\"的口径展开。表述为「我公司已具备该项能力」。"
        "见 [口径-现有已实现]。本系统已实现对路基路面的设计。"
    )
    issues = [
        i for i in draft_checks([{"node_id": "1", "title": "t", "content": content}], is_software_bid=False)
        if i["type"] == "ai_instruction_leak"
    ]
    assert len(issues) == 1
    assert "本系统" in issues[0]["detail"] and "的口径" in issues[0]["detail"]


# 正常投标文本里的「口径」＝计算/统计口径，不是写作指令——不得误报（宁可漏报不误报）
_BENIGN_KOUJING = [
    "工程量按招标工程量清单的计算口径计量，清单缺项按合同约定处理。",
    "综合单价按综合单价口径统计，不含暂列金额。",
    "报价按招标文件规定的口径编制，税率按一般计税口径取 9%。",
    "统计口径与招标文件保持一致：按自然月口径统计运维工单。",
    "本项目造价按 2024 定额口径测算，人工费按市场口径调整。",
    "安全文明施工费按费率口径计取，不再另计。",
    "按上述口径，雨水管设计流量计算如下。",
    "按照招标文件要求，本项目采用雨污分流制。",  # 「按照」+ 要求（无「的口径」）
    "本项目的设计口径为：设计使用年限 50 年，荷载等级城 A 级。",  # 「口径」作名词单独出现
]


@pytest.mark.parametrize("sentence", _BENIGN_KOUJING)
def test_normal_cost_accounting_koujing_not_flagged(sentence):
    for flag in (False, True, None):
        assert [
            i for i in draft_checks([{"node_id": "1", "title": "t", "content": sentence}], is_software_bid=flag)
            if i["type"] == "ai_instruction_leak"
        ] == [], (sentence, flag)


def test_meta_sick_sentences_flagged_regardless_of_subject():
    """指令元话语：软件标 / 非软件标 / 拿不准 都报。"""
    for sentence in _META_SICK_SENTENCES:
        for flag in (True, False, None):
            issues = [
                i for i in draft_checks([{"node_id": "1", "title": "t", "content": sentence}], is_software_bid=flag)
                if i["type"] == "ai_instruction_leak"
            ]
            assert issues, (sentence, flag)


def test_subject_sick_sentences_flagged_only_in_non_software_bid():
    """纯「本系统已实现…」：非软件标报（事故向导 08ebf7ed 的 28 处就是这种），软件标不报。"""
    for sentence in _SUBJECT_SICK_SENTENCES:
        flagged = [
            i for i in draft_checks([{"node_id": "1", "title": "t", "content": sentence}], is_software_bid=False)
            if i["type"] == "ai_instruction_leak"
        ]
        assert len(flagged) == 1, sentence  # 一章一条，不重复下发
        for flag in (True, None):
            assert [
                i for i in draft_checks([{"node_id": "1", "title": "t", "content": sentence}], is_software_bid=flag)
                if i["type"] == "ai_instruction_leak"
            ] == [], (sentence, flag)


def test_other_leak_patterns():
    explicit = [
        "表述为「我公司已具备该项能力」",
        "见 [口径-现有已实现] 道路工程设计",
        "[口径卡] 我方称谓全稿统一用「我方」",
        "该条口径为 existing",
        "能力条目状态：build",
        "本节按现有已实现的口径组织本章，逐项说明设计参数。",  # 模式②：无引号，但后面是对本章的叙述动作
        "按本项目建设内容的口径展开本方案。",  # 模式②
    ]
    for sentence in explicit:
        for flag in (True, False, None):
            assert [
                i for i in draft_checks([{"node_id": "1", "title": "t", "content": sentence}], is_software_bid=flag)
                if i["type"] == "ai_instruction_leak"
            ], (sentence, flag)


_NEUTRAL_DRAFT = [
    {"node_id": "1", "title": "总体方案", "content": (
        "## 1 总体方案\n\n我公司针对南堡工业园区新建道路工程编制本施工图设计方案。"
        "设计范围包括道路工程、雨水管网、污水管网及循环水管网。我公司已具备市政道路设计能力，"
        "依据我公司近三年完成的同类道路设计成果，本项目按《城市道路工程设计规范》执行。"
    )},
    {"node_id": "2", "title": "雨水管网", "content": (
        "## 2 雨水管网设计方案\n\n雨水系统采用雨污分流制，设计重现期 P=3 年。"
        "按招标文件第 8 章技术要求，管道最小设计坡度 0.3%。雨水系统与污水系统之间不设连通管。"
        "综合管廊结构的安全等级为二级，抗震设防烈度为 7 度。"
    )},
    {"node_id": "3", "title": "监测方案", "content": (
        "## 3 监测方案\n\n监测系统采用分层架构，感知层部署 120 个监测终端，平台层提供数据服务。"
        "系统建成后由我公司负责两年运维。"
    )},
]


def test_neutral_bid_text_zero_false_positives():
    # 中性正文：非软件标 / 软件标 / 拿不准 三种判定下都 0 报出
    for flag in (False, True, None):
        issues = [i for i in draft_checks(_NEUTRAL_DRAFT, is_software_bid=flag) if i["type"] == "ai_instruction_leak"]
        assert issues == [], flag


def test_benxi_tong_in_software_bid_not_flagged():
    software = {
        "basic": {"project_name": "AI辅助投标系统建设采购项目"},
        "tender_requirements": ["系统须支持标书解析"],
    }
    assert subject_is_software_bid(software) is True
    sections = [{"node_id": "1", "title": "架构", "content": "本系统采用微服务架构。本系统已实现对路基路面的设计。"}]
    assert [i for i in draft_checks(sections, is_software_bid=True) if i["type"] == "ai_instruction_leak"] == []


def test_benxi_tong_in_non_software_bid_flagged_as_error_with_node():
    sections = [
        {"node_id": "2.2", "title": "道路工程设计", "content": "本系统已实现对道路路基路面结构的设计。"},
        {"node_id": "2.4", "title": "污水管网", "content": "本系统已实现雨污完全分流。"},
        {"node_id": "3", "title": "干净章", "content": "污水管网按雨污分流设计，管材采用 HDPE 双壁波纹管。"},
    ]
    issues = [i for i in draft_checks(sections, is_software_bid=False) if i["type"] == "ai_instruction_leak"]
    assert [i["node_id"] for i in issues] == ["2.2", "2.4"]
    assert all(i["severity"] == "error" for i in issues)
    assert "非软件标的不得用「本系统」" in issues[0]["detail"]
    # 同样的正文，判定为软件标或拿不准 → 不报（宁可漏报不误报）
    for flag in (True, None):
        assert [i for i in draft_checks(sections, is_software_bid=flag) if i["type"] == "ai_instruction_leak"] == []


def test_draft_checks_default_keeps_legacy_behaviour():
    """不传 is_software_bid（存量调用方/V1 路径）＝拿不准：「本系统」不报，只查指令元话语。"""
    sections = [{"node_id": "1", "title": "t", "content": "本系统已实现对路基路面的设计。"}]
    assert [i for i in draft_checks(sections) if i["type"] == "ai_instruction_leak"] == []
    # 指令元话语不依赖判定，照报
    meta = [{"node_id": "1", "title": "t", "content": "本章按照\"本系统已实现\"的口径展开。"}]
    assert len([i for i in draft_checks(meta) if i["type"] == "ai_instruction_leak"]) == 1


# ------------------------------------------------------------------ auto_fix 接线


@pytest.mark.asyncio
async def test_auto_fix_turns_leak_into_targeted_finding(monkeypatch):
    """机检 error → 定向修订 finding（带类型与修复指令）→ 修订后复检清零。"""
    wiz.BidWizardReviewAgent.__init__  # noqa: B018  仅确认类可导入

    captured: list[dict] = []

    class _Agent:
        task_id = "t1"

        def __init__(self) -> None:
            self._check_cancel = lambda: None
            self._publish = lambda *a, **k: None

        async def _renumber_and_persist(self, current, info=None):
            return current

        async def _restore_revised_short_sections(self, items, **kwargs):
            # 修订后篇幅回补（2026-12-09）不在本用例的考察范围内；回补逻辑见 test_bid_wizard_length.py
            return items, []

        async def _revise_section(self, node, **kwargs):
            captured.append(kwargs)
            return {
                "node_id": node["node_id"],
                "title": node.get("title") or "",
                "content": "我公司已具备道路工程设计能力，依据近三年同类成果。",
            }

    agent = _Agent()
    spec = [{"node_id": "2.2", "title": "道路工程设计", "level": 2, "summary": "", "charts": []}]
    sections = [{"node_id": "2.2", "title": "道路工程设计", "content": "本系统已实现对道路路基路面的设计。"}]
    analysis = {"basic": {"project_name": "施工图设计服务"}, "tender_requirements": []}

    final, checks, info = await wiz.BidWizardReviewAgent.auto_fix_machine_errors(
        agent, spec=spec, requirements=None, analysis=analysis, sections=sections
    )
    assert info["initial_errors"] == 1
    assert "ai_instruction_leak" in wiz.AUTO_FIX_TYPE_HINTS
    joined = "".join(str(f.get("where") or "") + f["issue"] for f in captured[0]["node_findings"])
    assert "机检（ai_instruction_leak）" in joined
    assert "统一称谓" in joined
    assert info["remaining_errors"] == 0
    assert "本系统" not in final[0]["content"]
