"""严重度判定表（doc 33 的 3.3）单测.

纯函数，不依赖数据库与 LLM。覆盖：表命中 / 表存在但没对上 / 无表三条路径；A009 / B001 /
C001 / E001 各至少 3 条按规则文档反例构造的 symptom；"表外的等级不动、必带待确认"（2026-12-04 起
不再降成 major）；合规说明 / 无问题陈述行对没有表的规则同样认；同一检查项内实质严重度种类数 ≤2。

模型：symptom = (level, confirm)。level 是 critical / major / minor 或 keep（严重度不动）；
confirm 落到行上的 needs_confirmation（独立布尔字段，不是严重度的取值）。每个检查项另有
严重度上限 max_severity（"只能人工确认"的检查项封顶 major）。
"""

from __future__ import annotations

import random
import re
from pathlib import Path

import pytest

from backend.services.review_consolidation.pipeline import apply_severity_table
from backend.services.review_consolidation.severity_tables import (
    CRITICAL,
    KEEP,
    MAJOR,
    MINOR,
    SEVERITY_TABLES,
    _COMPILED,
    _TOPIC_NOUNS,
    has_issue_phrase,
    match_symptom,
    match_symptom_detail,
    resolve_severity,
    severity_kinds,
    table_for,
)


def _row(rule, item, text, *, severity="critical", inherited=False, pending=False, key=None):
    return {
        "key": key or f"{rule}-01-01", "rule_code": rule, "check_item": item, "title": text,
        "problem": text, "source_quote": "", "severity": severity, "severity_inherited": inherited,
        "needs_confirmation": pending, "confirm_reason": None, "group_primary": True, "origin": "atomic",
    }


A009 = {
    "识别": "招标文件否决条款识别与分类", "集中": "集中列出否决条款的响应检查",
    "分散": "分散否决条款的响应检查", "汇总": "否决条款检查结果汇总输出",
}
B001 = {
    "提取": "资格项要求提取与确认", "图片": "仅需图片型证明材料检查",
    "图文": "图片+文字型证明材料检查", "文字": "仅需文字型信息检查", "有效期": "资格项有效期检查",
    "截图": "截图证明力核对", "财务": "财务表逐年核对",
}
C001 = {"识别": "招标文件重点项识别与确认", "响应": "重点项响应情况检查", "汇总": "重点项检查结果汇总输出"}
E001 = {"公章": "投标人公章检查", "签字": "法定代表人或委托代理人签字检查", "完整": "签字盖章完整性检查"}
A004 = {"函": "投标函检查", "附录": "投标函附录逐项核对"}
REVIEW_ONLY = {  # 只能人工确认的检查项：对检查过程 / 汇总的评价，不是对投标文件的实质判定
    ("A009", A009["识别"]), ("A009", A009["汇总"]), ("B001", B001["提取"]),
    ("C001", C001["识别"]), ("C001", C001["汇总"]),
}
# 正则型关键词单独送入时要用的示例文本（每个有正则型 symptom 的规则一句；见 test_table_structure…）
_REGEX_SAMPLE = {"C001": "扣5分", "A004": "投标报价未填写", "B001": "缺 2023 年"}


def _judge(rule, item, text, *, severity="critical", ignore_seal_terms=False):
    row = _row(rule, item, text, severity=severity)
    stats = apply_severity_table([row], ignore_seal_terms=ignore_seal_terms)
    return row, stats


# ---------------------------------------------------------------------------
# 判定表自身：检查项名与规则文档一致、结构、种类数
# ---------------------------------------------------------------------------

def test_table_check_item_names_match_rule_documents():
    """判定表的检查项名必须与 docs/rules-all 下规则文档的「检查项名称」逐字一致、顺序相同."""
    rule_files = {
        "A004": "A004 投标函检查.md", "A009": "A009 明确否决条款检查.md", "B001": "B001 资格项检查.md",
        "C001": "C001 重点项（加星项）检查.md", "E001": "E001 签字盖章检查.md",
    }
    rules_dir = Path(__file__).resolve().parents[2] / "docs" / "rules-all"
    for code, filename in rule_files.items():
        doc = (rules_dir / filename).read_text(encoding="utf-8")
        names = [m.group(1).strip() for m in re.finditer(r"检查项名称\s*\n\s*(.+)", doc)]
        assert names, f"{filename} 里没解析出检查项名称"
        assert list(SEVERITY_TABLES[code]) == names, (code, list(SEVERITY_TABLES[code]), names)
    assert set(SEVERITY_TABLES) == set(rule_files), "加了判定表就要把它登记进这个测试"


@pytest.mark.parametrize("rule", list(SEVERITY_TABLES))
def test_at_most_two_real_severity_kinds_per_check_item(rule):
    """验收判据：同一检查项内实质严重度种类数 ≤2（除非判定表本身定义了多种）."""
    for item in SEVERITY_TABLES[rule]:
        assert len(severity_kinds(rule, item)) <= 2, (rule, item, severity_kinds(rule, item))


def test_substantive_check_items_have_exactly_two_kinds():
    """14 个有实质定级的检查项：恰好两档 = critical（坐实的不符合）+ major（形式瑕疵 / 待核对 或 扣分项）.

    5 个"只能人工确认"的检查项：只有 major 一档。没有单档、没有三档。
    """
    kinds_by_item = {(r, i): severity_kinds(r, i) for r, items in SEVERITY_TABLES.items() for i in items}
    for key, kinds in kinds_by_item.items():
        expected = [MAJOR] if key in REVIEW_ONLY else [MAJOR, CRITICAL]
        assert kinds == expected, (key, kinds)
    assert sum(1 for k in kinds_by_item if k not in REVIEW_ONLY) == 14


def test_table_structure_catch_all_last_and_symptoms_reachable():
    for rule, items in _COMPILED.items():
        for item, table in items.items():
            symptoms = [s for s, _ in table.symptoms]
            # 兜底行在最后：没有措辞、严重度不动、一律待确认（表外的不许自行定级）
            assert symptoms[-1].level == KEEP and not symptoms[-1].match and symptoms[-1].confirm
            assert sum(1 for s in symptoms if not s.match) == 1, (rule, item)      # 兜底行只有一条
            assert any(s.match for s in symptoms), (rule, item)
            # 只有"只能人工确认"的检查项才封顶 major
            is_review_only = (rule, item) in REVIEW_ONLY
            assert (table.max_severity == MAJOR) is is_review_only, (rule, item, table.max_severity)
            for s in symptoms[:-1]:
                assert s.level in (CRITICAL, MAJOR, MINOR, KEEP) and s.match
                assert s.level != KEEP or s.confirm, (rule, item, s)     # keep 且带措辞的必须待确认
                # 每个关键词作为文本单独送入，至少要命中"某条带措辞的 symptom"（不落到兜底行）
                for kw in s.match:
                    sample = kw if re.escape(kw) == kw else _REGEX_SAMPLE[rule]
                    assert resolve_severity(rule, item, sample)["source"] == "table", (rule, item, kw)


# ---------------------------------------------------------------------------
# 三条路径：表命中 / 没对上 / 无表
# ---------------------------------------------------------------------------

def test_table_hit_overrides_llm_severity_and_records_source():
    row, stats = _judge("E001", E001["公章"], "投标函落款处未加盖公章", severity="minor")   # 模型判了 minor
    assert row["severity"] == "critical" and row["severity_source"] == "table"
    assert row["severity_inherited"] is False
    assert row["severity_before_table"] == "minor"             # 原等级留档
    assert row["needs_confirmation"] is False
    assert stats["table"] == 1 and stats["changed"] == 1 and stats["confirm"] == 0


def test_table_hit_confirm_unifies_unclear_cases_to_major():
    """看不清 / 无法辨认：不论模型原来判哪一档，统一为 major + 待确认（口径统一正是 3.3 的目的）."""
    for model_severity, expected_before in (("critical", "critical"), ("minor", "minor")):
        row, stats = _judge("E001", E001["公章"], "加盖的公章模糊不清，无法辨认投标人名称",
                            severity=model_severity)
        assert row["severity"] == MAJOR and row["needs_confirmation"] is True
        assert "核对原件" in row["confirm_reason"] and row["severity_source"] == "table"
        assert row["severity_before_table"] == expected_before
        assert stats["confirm"] == 1 and stats["changed"] == 1
    # 模型本来就判 major：等级不变，不留 severity_before_table
    same, _ = _judge("E001", E001["签字"], "签字模糊不清，无法辨认", severity="major")
    assert same["severity"] == MAJOR and "severity_before_table" not in same


def test_table_exists_but_no_symptom_matches_keeps_level_and_needs_confirmation():
    """表外的行一律待确认、等级不动（2026-12-04 起不再降成 major：38 号复盘里被降的 37 行中
    「报价超最高限价」「全文未见投标人公章」这类真废标项有二十多行，降级把它们藏了起来）."""
    row, stats = _judge("E001", E001["公章"], "落款处印章的排版位置偏右上")     # 表里没有这种措辞
    assert row["needs_confirmation"] is True and "判定表" in row["confirm_reason"]
    assert "按子代理判定的「严重」保留" in row["confirm_reason"]
    assert row["severity"] == "critical"                          # 子代理判的 critical 保留
    assert "severity_before_table" not in row                     # 等级没变就不留档
    assert row["severity_source"] == "table_unmatched"
    assert stats["table_unmatched"] == 1 and stats["changed"] == 0 and stats["capped"] == 0
    assert stats["confirm"] == 1
    # 原本是 major / minor 的：只标待确认，等级不动
    low, _ = _judge("E001", E001["公章"], "落款处印章的排版位置偏右上", severity="minor")
    assert low["severity"] == "minor" and low["needs_confirmation"] is True and "severity_before_table" not in low
    assert "按子代理判定的「一般」保留" in low["confirm_reason"]


def test_review_only_check_items_cap_severity_at_major():
    """只能人工确认的检查项：不论模型给什么，严重度封顶 major 且一律待确认."""
    row, _ = _judge("A009", A009["识别"], "未完整识别招标文件中的否决条款，遗漏重要否决项", severity="critical")
    assert row["severity"] == "major" and row["needs_confirmation"] is True
    assert row["severity_source"] == "table" and row["severity_before_table"] == "critical"
    # 表外措辞同样封顶
    row, _ = _judge("C001", C001["汇总"], "汇总输出的格式与模板不一致", severity="critical")
    assert row["severity"] == "major" and row["needs_confirmation"] is True
    assert row["severity_source"] == "table_unmatched"
    # 本来就不超过 major 的不动
    row, _ = _judge("B001", B001["提取"], "遗漏关键资格项", severity="major")
    assert row["severity"] == "major" and "severity_before_table" not in row


@pytest.mark.parametrize(
    "item, text, level, confirm",
    [
        # 截图证明力（2026-12-05 用户反馈 P0-4）：宣威标书里查询时间早于公告发布之日的截图被放过
        ("截图", "所附「信用中国」截图显示的查询时间早于公告发布之日", CRITICAL, False),
        ("截图", "截图只截了网站首页，看不到查询结果", CRITICAL, False),
        ("截图", "截图的查询对象名称与投标人名称不一致", CRITICAL, False),
        ("截图", "未提供国家企业信用信息公示系统的查询截图", CRITICAL, False),
        ("截图", "截图上的查询时间无法辨认", MAJOR, True),
        ("截图", "截图上看不到查询时间，无法确认查询时点", MAJOR, True),
        # 财务表逐年核对：缺年份、勾稽对不上都是坐实的不符合
        ("财务", "财务状况表只有 2024、2025 两个年度，缺 2023 年", CRITICAL, False),
        ("财务", "2023 年度资产总计 5000 万元，负债合计与所有者权益合计之和为 3800 万元，不一致", CRITICAL, False),
        ("财务", "财务状况表单位一栏未填写", CRITICAL, False),
        ("财务", "财务数据单位未注明，无法判断是元还是万元", MAJOR, True),
    ],
)
def test_b001_screenshot_and_finance_items(item, text, level, confirm):
    row, stats = _judge("B001", B001[item], text, severity="minor")
    assert row["severity"] == level and row["needs_confirmation"] is confirm
    assert row["severity_source"] == "table" and stats["table"] == 1


@pytest.mark.parametrize("item", [B001["截图"], B001["财务"]])
def test_b001_new_items_keep_positive_statements_out(item):
    """合规陈述不是不符合项：两个新检查项沿用全表共用的合规陈述识别."""
    for text in ("三个年度的资产总计与负债及所有者权益之和一致，与审计报告相符",
                 "查询截图时间在公告发布之日后，查询对象与投标人名称一致，未发现失信记录"):
        row = _row("B001", item, text, severity="critical")
        apply_severity_table([row])
        assert row["severity"] == "minor" and row["severity_source"] == "compliant_statement", text
        assert row["needs_confirmation"] is False


def test_rule_without_table_keeps_llm_or_inherited_severity():
    llm = _row("A003", "基本招标要求检查", "投标保证金金额与招标文件不符", severity="major")
    inherited = _row("D001", "业绩核对", "业绩二名称与合同不一致", severity="major", inherited=True, key="k2")
    stats = apply_severity_table([llm, inherited])
    assert llm["severity"] == "major" and llm["severity_source"] == "llm"
    assert inherited["severity"] == "major" and inherited["severity_source"] == "inherited"
    assert "severity_before_table" not in llm and not llm["needs_confirmation"]
    assert stats["llm"] == 1 and stats["inherited"] == 1 and stats["table"] == 0
    # 规则有表、但这个检查项不在表里 → 也维持现状
    row, _ = _judge("E001", "报告格式检查", "投标函未加盖公章", severity="major")
    assert row["severity"] == "major" and row["severity_source"] == "llm"


def test_disabled_switch_only_annotates_source():
    row = _row("E001", E001["公章"], "投标函落款处未加盖公章", severity="minor")
    stats = apply_severity_table([row], enabled=False)
    assert row["severity"] == "minor" and row["severity_source"] == "llm"
    assert stats == {"table": 0, "table_unmatched": 0, "compliant_statement": 0, "table_low_label": 0,
                     "changed": 0, "capped": 0, "confirm": 0, "llm": 1, "inherited": 0, "skipped": 0}


def test_only_new_skips_rows_already_judged():
    rows = [
        _row("E001", E001["公章"], "投标函落款处未加盖公章", severity="minor", key="a"),
        _row("E001", E001["签字"], "法定代表人签字位置空白", severity="minor", key="b"),
    ]
    rows[0]["severity_source"] = "table"                       # 已处理过（例如矛盾调和之前）
    rows[0]["severity"] = "major"                              # 且已被调和降级
    stats = apply_severity_table(rows, only_new=True)
    assert rows[0]["severity"] == "major" and stats["skipped"] == 1     # 不把降下来的等级升回去
    assert rows[1]["severity"] == "critical" and stats["table"] == 1


def test_apply_is_robust_to_junk_and_preserves_pending_reason():
    rows = [None, "junk", {"key": "x"}, _row("E001", E001["公章"], "公章模糊", pending=True)]
    rows[3]["confirm_reason"] = "印章需核对原件"
    apply_severity_table(rows)
    assert rows[3]["confirm_reason"] == "印章需核对原件"       # 已有待确认理由的不覆盖


# ---------------------------------------------------------------------------
# 真实 symptom 映射：按规则文档的反例构造
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key, text, expected", [
    # 检查项 2「集中列出否决条款的响应检查」反例
    ("集中", "7.1 否决条款响应章节，招标文件集中列出了5项否决情况，但未提供对应承诺函", CRITICAL),
    ("集中", "提供了承诺函但仅响应了3项，遗漏2项", CRITICAL),
    ("集中", "承诺函中对否决情况的响应表述模糊，不符合要求", CRITICAL),
    ("集中", "承诺函未按要求盖章", CRITICAL),
    # 检查项 3「分散否决条款的响应检查」反例
    ("分散", "招标文件要求提供无行贿犯罪记录证明，但未提供", CRITICAL),
    ("分散", "提供了营业执照但内容解析后发现已过期，不符合要求", CRITICAL),
    ("分散", "证明材料中的企业名称与投标函中填写的投标人名称不一致", CRITICAL),
    ("分散", "提供了证明材料但模糊不清，无法识别关键信息", "confirm"),
])
def test_a009_symptoms(key, text, expected):
    row, _ = _judge("A009", A009[key], text, severity="major")
    if expected == "confirm":
        assert row["needs_confirmation"] is True and row["severity"] == MAJOR     # 看不清：统一 major
    else:
        assert row["severity"] == CRITICAL and row["severity_source"] == "table"
        assert row["needs_confirmation"] is False


@pytest.mark.parametrize("key, text, expected", [
    # 「仅需图片型证明材料检查」反例
    ("图片", "招标文件要求提供营业执照扫描件，但未提供任何图片", CRITICAL),
    ("图片", "提供的营业执照扫描件模糊不清，无法识别关键信息", "confirm"),
    ("图片", "营业执照提取的企业名称与投标函中填写的企业名称不一致", CRITICAL),
    ("图片", "营业执照的成立日期晚于招标文件要求的时间，不符合资格项要求", CRITICAL),
    # 「图片+文字型证明材料检查」反例
    ("图文", "提供了资质证书扫描件，但资格审查表中资质等级未填写", CRITICAL),
    ("图文", "资质证书提取的资质等级为一级，资格审查表中填写为二级，两者不一致", CRITICAL),
    ("图文", "资质证书的有效期已过，不符合招标文件资格项要求", CRITICAL),
    # 「仅需文字型信息检查」反例
    ("文字", "财务状况表中近三年净利润数据未填写，存在空缺", CRITICAL),
    ("文字", "一处填写的营业收入为1000万，另一处填写为1200万，前后不一致", CRITICAL),
    # 「资格项有效期检查」反例
    ("有效期", "安全生产许可证有效期截止日早于投标文件递交截止日，证书已失效", CRITICAL),
    ("有效期", "资质证书有效期起始日晚于招标文件获取开始日期，无法覆盖招标全周期", CRITICAL),
])
def test_b001_symptoms(key, text, expected):
    row, _ = _judge("B001", B001[key], text, severity="minor")
    if expected == "confirm":
        assert row["needs_confirmation"] is True and row["severity"] == MAJOR     # 看不清：统一 major
    else:
        assert row["severity"] == CRITICAL and row["severity_source"] == "table"


@pytest.mark.parametrize("key, text, expected", [
    # 「重点项响应情况检查」反例：规则文档自己区分废标项与扣分项
    ("响应", "招标文件要求投标有效期为90天，投标文件中填写为60天，不符合要求，该重点项为废标项", CRITICAL),
    ("响应", "招标文件要求提供近3年同类项目业绩不少于5个，投标文件仅提供了3个，该重点项扣5分", MAJOR),
    ("响应", "招标文件要求质保期为3年，投标文件中未明确响应，该重点项扣3分", MAJOR),
    ("响应", "招标文件要求质保期为3年，投标文件中未明确响应", "unmatched"),   # 没说废标也没说扣分
])
def test_c001_symptoms(key, text, expected):
    row, _ = _judge("C001", C001[key], text, severity="major")
    if expected == "unmatched":
        assert row["needs_confirmation"] is True and row["severity"] == "major"
        assert row["severity_source"] == "table_unmatched"
    else:
        assert row["severity"] == expected and row["severity_source"] == "table"


@pytest.mark.parametrize("key, text, expected", [
    # 「投标人公章检查」反例
    ("公章", "投标函落款处有投标人信息但未加盖任何公章", CRITICAL),
    ("公章", "加盖了合同章而非投标人公章", CRITICAL),
    ("公章", "加盖的公章模糊不清，无法辨认投标人名称", "confirm"),
    ("公章", "公章中的投标人名称与投标文件中填写的投标人名称不一致", CRITICAL),
    # 「法定代表人或委托代理人签字检查」反例
    ("签字", "法定代表人签字位置空白，未提供任何签字", CRITICAL),
    ("签字", "仅打印了法定代表人姓名，无手写签字或有效电子签章", CRITICAL),
    ("签字", "签字模糊不清，无法辨认", "confirm"),
    # 「签字盖章完整性检查」反例
    ("完整", "投标函落款处仅加盖了公章，无法定代表人或委托代理人签字", CRITICAL),
    ("完整", "承诺函落款处仅有签字，未加盖公章", CRITICAL),
    ("完整", "投标文件中有多处承诺函，部分已签字盖章，部分遗漏", CRITICAL),
])
def test_e001_symptoms(key, text, expected):
    row, _ = _judge("E001", E001[key], text, severity="minor")
    if expected == "confirm":
        assert row["needs_confirmation"] is True and row["severity"] == MAJOR     # 看不清：统一 major
    else:
        assert row["severity"] == CRITICAL and row["severity_source"] == "table"


# ---------------------------------------------------------------------------
# 性质测试：表外的等级不动、必带待确认；种类数收敛
# ---------------------------------------------------------------------------

_WORDS = ["公章", "签字", "营业执照", "资质证书", "业绩", "承诺函", "财务报表", "目录", "标点", "格式",
          "未加盖", "未提供", "空白", "缺失", "模糊", "不一致", "过期", "排版", "字体", "行距", "页边距"]


def test_random_text_table_unmatched_keeps_level_and_needs_confirmation():
    """随机拼出的措辞：表没认出来的，等级不动（只受检查项上限约束）、必须标待确认，也不许被当成合规陈述
    （2026-12-04 起表外不再降成 major：降级会把「报价超最高限价」这类真废标项藏起来）."""
    rng = random.Random(2026)
    unmatched = matched = 0
    for _ in range(3000):
        rule = rng.choice(list(SEVERITY_TABLES))
        item = rng.choice(list(SEVERITY_TABLES[rule]))
        text = "".join(rng.choice(_WORDS) for _ in range(rng.randint(1, 4)))
        row, _ = _judge(rule, item, text, severity="critical")
        if row["severity_source"] == "table_unmatched":
            unmatched += 1
            cap = _COMPILED[rule][item].max_severity
            assert row["severity"] == cap and row["needs_confirmation"] is True, (rule, item, text, row)
            assert "判定表" in row["confirm_reason"], (rule, item, text, row)
        else:
            matched += 1
            assert row["severity_source"] == "table", (rule, item, text, row["severity_source"])
    assert unmatched > 100 and matched > 100                    # 两类都被随机覆盖到


def test_random_checklists_respect_declared_kinds_and_cap():
    """映射后的等级来路清楚，且都不超过检查项上限：
    命中有实质定级的 symptom → 声明的等级；表外 → 原等级（必带待确认）；
    行里自带低标签 / 合规陈述 → minor；其余（keep）→ 不动."""
    rng = random.Random(99)
    samples = [
        "投标函落款处未加盖公章", "公章模糊不清", "仅打印了姓名", "承诺函落款处仅有签字", "排版位置偏右上",
        "营业执照未提供", "执照已过期", "无法辨认", "该重点项扣5分", "该重点项为废标项", "未明确响应",
        "仅响应了3项", "目录页码不符", "字体不统一", "遗漏重要否决项", "未完整识别",
    ]
    rows = []
    for i in range(900):
        rule = rng.choice(list(SEVERITY_TABLES))
        item = rng.choice(list(SEVERITY_TABLES[rule]))
        rows.append(_row(
            rule, item, rng.choice(samples),
            severity=rng.choice(["critical", "major", "minor"]), key=f"r{i}",
        ))
    apply_severity_table(rows)
    for r in rows:
        declared = set(severity_kinds(r["rule_code"], r["check_item"]))
        before = r.get("severity_before_table", r["severity"])
        cap = _COMPILED[r["rule_code"]][r["check_item"]].max_severity
        rank = {MINOR: 1, MAJOR: 2, CRITICAL: 3}
        source = r["severity_source"]
        if source == "table" and r["severity"] != before:
            assert r["severity"] in declared, (r["rule_code"], r["check_item"], r["severity"], declared)  # 表定的
        elif source in ("table_low_label", "compliant_statement"):
            assert r["severity"] == MINOR, r
        else:
            expected = cap if rank[before] > rank[cap] else before          # 表外 / keep：原等级，只受检查项上限约束
            assert r["severity"] == expected, (r["rule_code"], r["check_item"], before, r["severity"])
            if source == "table_unmatched":
                assert r["needs_confirmation"] is True, r                  # 表外必带待确认
        assert rank[r["severity"]] <= rank[cap]
    # 每个检查项内出现的实质等级：表定档 ∪（表外 / keep 保留下来的原判，这些行必带待确认）
    seen_kinds: dict = {}
    for r in rows:
        key = (r["rule_code"], r["check_item"])
        seen_kinds.setdefault(key, set()).add(r["severity"])
        if r["severity"] not in severity_kinds(*key) and r["severity_source"] in ("table", "table_unmatched"):
            assert r["needs_confirmation"] is True, r          # 不在声明种类里的等级只能出现在待确认行
    for key, kinds in seen_kinds.items():
        assert kinds <= set(severity_kinds(*key)) | {MINOR, MAJOR}, (key, kinds)
        assert CRITICAL not in kinds or CRITICAL in severity_kinds(*key)  # critical 只能来自判定表


def test_real_shape_samples_converge_and_never_mix_critical_with_minor():
    """真实形态的样例 × 模型乱判的三种等级：映射后坐实的 = critical、看不清的 = major，绝不出现 minor."""
    real = {
        ("E001", E001["公章"]): ["投标函落款处未加盖公章", "加盖了合同章而非投标人公章",
                                 "公章模糊不清，无法辨认投标人名称", "公章中的名称与投标文件不一致"],
        ("B001", B001["图片"]): ["营业执照未提供任何图片", "执照模糊不清", "企业名称不一致", "执照已过期"],
        ("A009", A009["集中"]): ["未提供对应承诺函", "仅响应了3项", "承诺函未按要求盖章"],
    }
    for (rule, item), texts in real.items():
        kinds = set()
        for text in texts:
            for model_severity in ("critical", "major", "minor"):
                row, _ = _judge(rule, item, text, severity=model_severity)
                kinds.add(row["severity"])
        # "签章缺失 / 证照问题"类不再出现 critical 与 minor 并存
        assert CRITICAL in kinds and kinds <= {CRITICAL, MAJOR}, (rule, item, kinds)


def test_minor_rows_only_change_when_the_table_says_so():
    """模型给 minor 的行：表认出具体措辞才按表定级；表外的只标待确认，等级不动."""
    row, _ = _judge("E001", E001["公章"], "落款处印章的排版位置偏右上", severity="minor")
    assert row["severity"] == "minor" and row["needs_confirmation"] is True
    # "只能人工确认"的检查项：keep = 等级不动
    row, _ = _judge("A009", A009["识别"], "未完整识别", severity="minor")
    assert row["severity"] == "minor" and row["needs_confirmation"] is True


def test_resolve_severity_direct_api():
    assert resolve_severity("A003", "基本招标要求检查", "未加盖公章")["source"] is None
    assert resolve_severity("E001", "完全不认识的检查项", "未加盖公章")["source"] is None
    r = resolve_severity("E001", E001["公章"], "未加盖公章")
    assert r["source"] == "table" and r["level"] == CRITICAL and r["confirm"] is False
    assert r["max_severity"] == CRITICAL
    # markdown 强调标记不影响匹配
    assert resolve_severity("E001", E001["公章"], "**未加盖**`公章`")["level"] == CRITICAL
    # 表外：level=keep、confirm=True、source=table_unmatched
    r = resolve_severity("E001", E001["公章"], "排版偏右上")
    assert r == {"matched": r["matched"], "keyword": None, "level": KEEP, "confirm": True,
                 "source": "table_unmatched", "max_severity": CRITICAL}
    assert table_for("A004", "x") is None and table_for(None, None) is None


def test_check_item_name_tolerates_rewritten_title():
    """子代理偶尔改写标题首尾：互为子串且短的一方 ≥6 字时仍能对上表."""
    assert table_for("E001", "投标人公章检查") is table_for("E001", "投标人公章检查（完整）")
    assert table_for("E001", "") is None
    assert table_for("E001", "章") is None                             # 太短不冒认


# ---------------------------------------------------------------------------
# A004 投标函检查（2026-12-05 加表）：按后果定——关键信息缺失 / 实质承诺不满足 = critical，
# 缺单位 / 用字 / 联系信息 = major。样例取自用户反馈（附录履约担保金额写「8」、招标文件为「8%」）
# 与生产真实行（见回放 doc/workspace/40-…）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key, text, expected", [
    # 关键信息缺失 / 实质承诺不满足 / 指向别的项目
    ("函", "投标函第1条投标总报价（大写、小写）未填写，均为空白", CRITICAL),
    ("函", "投标函整份缺失，全部手填项无法核查", CRITICAL),
    ("函", "投标函含税投标总报价98880.00元，超过不含税最高限价93060元", CRITICAL),
    ("函", "投标函第4条投标有效期天数空白", CRITICAL),
    ("函", "响应函全文未填写服务期限，未对包1服务期限作出响应", CRITICAL),
    ("函", "投标函落款投标人栏误填为项目名称，未填写投标人全称", CRITICAL),
    ("函", "投标函未加盖投标人公章", CRITICAL),
    ("函", "投标函抬头模板占位文字未替换为招标人名称", CRITICAL),
    ("函", "招标文件工期为180日历天，投标函填写为200日历天，与招标文件要求不一致", CRITICAL),
    # 形式类：缺单位、用字、联系信息、时限未量化、模板残留
    ("附录", "投标函附录「履约担保金额」写作「缴纳中标总金额 8 的履约保证金」，招标文件要求为合同总价的8%，缺少百分号", MAJOR),
    ("附录", "投标函附录序号6履约担保金额未注明单位，数值与招标文件不一致", MAJOR),
    ("函", "响应函项目名称末尾多出标点“.”，与招标文件项目名称文字不一致", MAJOR),
    ("函", "投标函项目名称多「工程」二字，与招标文件项目名称文字不完全一致", MAJOR),
    ("函", "投标函“邮政编码”与授权委托书登记信息不一致", MAJOR),
    ("函", "响应函第4条仅写“本响应有效期满足采购文件要求”，有效期未量化", MAJOR),
    ("函", "附件1询价报价函五处已填实际信息后仍保留模板提示文字，属文字信息未清理", MAJOR),
    ("函", "投标函第3条保证金金额88000元与投标函附录“免缴纳”的提交状态不一致", MAJOR),
])
def test_a004_symptoms(key, text, expected):
    row, _ = _judge("A004", A004[key], text, severity="minor" if expected == CRITICAL else CRITICAL)
    assert row["severity"] == expected and row["severity_source"] == "table", (text, row)
    assert row["needs_confirmation"] is False


def test_a004_date_after_deadline_is_major_and_needs_confirmation():
    """落款日期晚于截止时间：多按澄清处理——major + 待确认，由人工判断是否影响有效性."""
    row, _ = _judge("A004", A004["函"], "投标函落款日期填写为2026年12月7日，晚于招标文件规定的递交截止时间", severity="critical")
    assert row["severity"] == MAJOR and row["needs_confirmation"] is True and row["confirm_reason"]
    assert row["severity_before_table"] == CRITICAL


def test_a004_seal_symptom_skipped_when_e001_not_selected():
    """未勾选 E001：签章类症状整条不参与——纯签章行由 E001 范围守卫过滤，这里只保证剩下的词不再把它定成 critical."""
    text = "投标函落款处未加盖公章"
    row, _ = _judge("A004", A004["函"], text, severity="major")
    assert row["severity"] == CRITICAL                                   # 勾了 E001：按表 critical
    row, _ = _judge("A004", A004["函"], text, severity="major", ignore_seal_terms=True)
    assert row["severity"] == MAJOR and row["severity_source"] == "table_unmatched"
    # 没签章 + 没填姓名：实质部分（未填写）照常定级
    row, _ = _judge("A004", A004["函"], "投标函落款“法定代表人”栏仅有模板占位文字，未填写法定代表人真实姓名",
                    severity="major", ignore_seal_terms=True)
    assert row["severity"] == CRITICAL


def test_a004_regex_does_not_match_across_clause_or_quotation():
    """正则型的 symptom 不跨句读、不跨引号与数字：引的是招标文件的要求，不是说这一行有问题."""
    for text in (
        "资格项有效期检查未发现不符合项",
        "投标有效期90天（或不少于90天），满足招标文件要求",
        "履约担保金额与招标文件要求一致",
    ):
        row, _ = _judge("A004", A004["附录"], text, severity="major")
        assert row["severity"] != CRITICAL or row["severity_source"] == "table_unmatched", (text, row)


def test_positive_assertion_rows_are_not_problems():
    """原子化把说明里逐项核对的肯定性结论也拆成了行（「…与招标文件一致」）：按合规说明列出，不再当严重问题."""
    for text in (
        "项目地点、工程概况、监测服务内容与招标文件一致",
        "报价人名称与营业执照工商注册名称完全一致",
        "报价合计 65000 元与明细（28000+28000+1000+4000+4000）算术相符，全篇仅此一处报价，前后统一",
        "成果交付表述与招标文件“四、2”一致（7 个工作日）",
    ):
        for rule, item in (("A004", A004["函"]), ("A011", "项目名称全文一致性"), ("A006", "授权委托书信息检查")):
            row, _ = _judge(rule, item, text, severity="critical")
            assert row["severity_source"] == "compliant_statement", (rule, text, row)
            assert row["severity"] == MINOR and row["needs_confirmation"] is False
    # 不是肯定的句子不能放过：「不完全一致」是问题；一致之后转折、带问题措辞的仍是问题
    for text in (
        "投标人名称与营业执照不完全一致",
        "投标报价与开标一览表一致，但未加盖公章",
        "投标函与开标一览表报价一致，超最高限价",
        "人员信息一致性核对无矛盾，委托代理人姓名与承诺函不一致",
    ):
        row, _ = _judge("A004", A004["函"], text, severity="critical")
        assert row["severity_source"] != "compliant_statement", (text, row)


def test_keyword_union_stays_safe_for_compliant_statements():
    """全表关键词并集要认合规说明行：A004 加表时它的正则型 symptom 跨着话题名词命中过——
    「资格项有效期检查未发现不符合项」被"有效期…不符"当成问题措辞，别的规则的合规说明行跟着遭殃。"""
    for body in (
        "资格项有效期检查未发现不符合项",
        "西安明程国际物流有限公司保证金材料经检查无不符合项",
        "未发现复制残留的其他项目编号",
        "授权委托书投标日期与响应函（投标函）投标日期完全一致，未发现日期矛盾或格式错误",
        "投标有效期90天（或不少于90天），满足招标文件要求",
        "落款日期不晚于投标截止时间",
        "投标函落款处未超最高限价",
    ):
        assert not has_issue_phrase(body), body
    # 该认出来的问题措辞照旧认得（正则型的也在并集里）
    for body in (
        "投标函含税总报价超过不含税最高限价93060元",
        "招标文件工期为180日历天，投标函填写为200日历天，与招标文件要求不一致",
        "投标函抬头模板占位文字未替换为招标人名称",
    ):
        assert has_issue_phrase(body), body


# ---------------------------------------------------------------------------
# 否定语境（2026-11-29 预发布任务 B）：「没有这个问题」不能判成有问题
# ---------------------------------------------------------------------------

# (规则, 检查项, 句子里被否定的关键词, 期望：critical=仍按表命中 / unmatched=表外待确认)
_NEGATED_CASES = [
    ("A009", "集中", "遗漏", "承诺函/承诺书均已提供且逐条响应无遗漏"),
    ("A009", "集中", "遗漏", "逐条响应，未发现任何遗漏"),
    ("A009", "集中", "遗漏", "对照否决条款逐项核对，不存在遗漏"),
    ("A009", "集中", "遗漏", "未出现遗漏"),
    ("A009", "集中", "遗漏", "响应完整，并未遗漏任何一项"),
    ("A009", "集中", "遗漏", "均无遗漏"),
    ("A009", "集中", "缺失", "经核对该页无缺失"),
    ("A009", "集中", "缺失", "没有缺失"),
    ("A009", "集中", "空白", "各栏均已填写，无空白"),
    ("A009", "分散", "不符合", "未发现不符合项"),
    ("A009", "分散", "不符", "无不符"),
    ("A009", "分散", "不一致", "两处名称一致，未发现不一致"),
    ("A009", "分散", "伪造", "材料真实，并非伪造"),
    ("B001", "有效期", "失效", "证照均在有效期内，未失效"),
    ("B001", "有效期", "过期", "经核对，证书未过期"),
    ("B001", "图片", "缺失", "未发现存在缺失"),
    ("C001", "响应", "废标", "该情形不构成废标"),
    ("E001", "签字", "打印", "签字均为手写，并非打印体"),
    ("E001", "签字", "未签字", "并无未签字的情形"),
    ("E001", "公章", "未加盖", "没有未加盖公章的页面"),
    ("E001", "公章", "合同章", "所盖印章为投标人公章，并非合同章"),
]


@pytest.mark.parametrize("rule_key, item_key, keyword, text", _NEGATED_CASES)
def test_keyword_in_negated_context_does_not_match(rule_key, item_key, keyword, text):
    rule = {"A009": A009, "B001": B001, "C001": C001, "E001": E001}[rule_key]
    table = table_for(rule_key, rule[item_key])
    matched = match_symptom(table, text)
    assert keyword not in matched.match, (rule_key, item_key, keyword, text, matched)
    # 整句只有这一个被否定的关键词 → 落到兜底行（表外待确认，等级不动）
    assert not matched.match, (rule_key, item_key, text, matched)
    row = _row(rule_key, rule[item_key], "", severity="minor")      # 标题是中性的：不触发「合规说明行」
    row.update(title="核查情况说明", problem=text)
    stats = apply_severity_table([row])
    assert row["severity"] == "minor" and row["needs_confirmation"] is True
    assert row["severity_source"] == "table_unmatched" and stats["table"] == 0


# 否定词后面隔了别的成分，说的就不是这个关键词——仍是真问题
_NOT_NEGATION_CASES = [
    ("A009", "集中", "未逐条响应，存在遗漏"),
    ("A009", "集中", "无日期的承诺函遗漏了签字页"),
    ("A009", "分散", "提供了证明材料但内容与要求不符"),
    ("B001", "有效期", "证书已失效"),
    ("B001", "图片", "没有营业执照，亦未提供其他主体资格证明"),
    ("C001", "响应", "未按要求填写，该重点项为废标项"),
    ("E001", "签字", "未盖章处缺失签字"),
    ("E001", "签字", "表格中不应有的空白栏"),
    ("E001", "签字", "签字处空白"),
    ("E001", "公章", "未发现公章，仅有合同章"),
    ("E001", "公章", "提供的是合同章"),
    ("E001", "公章", "除首页外均未加盖公章"),
    ("E001", "公章", "未发现提供合同章"),
]


@pytest.mark.parametrize("rule_key, item_key, text", _NOT_NEGATION_CASES)
def test_negator_separated_from_keyword_is_still_a_hit(rule_key, item_key, text):
    rule = {"A009": A009, "B001": B001, "C001": C001, "E001": E001}[rule_key]
    row, stats = _judge(rule_key, rule[item_key], text, severity="minor")
    assert row["severity"] == CRITICAL and row["severity_source"] == "table", (rule_key, item_key, text)
    assert stats["table"] == 1


_NEG_MULTI = ["未发现", "不存在", "未出现", "未见", "并非", "并不能", "无法认定", "不得", "没有", "并无", "均无",
              "并不", "均未", "并未"]
_FILLERS = ["", "任何", "存在", "出现", "的", "任何的", "存在任何"]


def _literal_keywords():
    for rule, items in SEVERITY_TABLES.items():
        for item, (symptoms, _) in items.items():
            for s in symptoms:
                for kw in s.match:
                    if re.escape(kw) == kw:
                        yield rule, item, kw


def _table_keywords(rule, item):
    return [kw for s, _ in _COMPILED[rule][item].symptoms for kw in s.match]


def _all_literal_keywords():
    """全部判定表的字面量关键词（has_issue_phrase 用的是全表并集，拼出来的词可能在别的表里）."""
    return {kw for rule, item, kw in _literal_keywords()}


def test_negator_before_any_keyword_is_never_a_hit():
    """多字否定词（可带衬字）紧挨着任何一个关键词：这个关键词都不算命中.

    否定词末字与关键词首字拼出了另一个关键词的（「均未」+「响应表述模糊」里的「未响应」）不算：
    那是拼出来的另一句话（「均未响应」本身就是没响应）。拼出来的词在别的表里也一样
    （「均未」+「盖章状态无法确认」里的「未盖」是 E001 的词；has_issue_phrase 查的是全表并集）.
    """
    checked = skipped = 0
    every = _all_literal_keywords()
    for rule, item, kw in _literal_keywords():
        for neg in _NEG_MULTI:
            for fill in _FILLERS:
                text = f"经核查，{neg}{fill}{kw}。"
                if any(k != kw and k in text and k not in kw for k in every):
                    skipped += 1
                    continue
                matched = match_symptom(table_for(rule, item), text)
                assert kw not in matched.match, (rule, item, neg, fill, kw, matched)
                assert not has_issue_phrase(text), (rule, item, neg, fill, kw)
                checked += 1
    assert checked > 1500 and skipped < 1500, (checked, skipped)


def test_negator_with_other_words_in_between_stays_a_hit():
    """否定词和关键词之间隔了别的成分（不是衬字）：仍是命中."""
    checked = 0
    for rule, item, kw in _literal_keywords():
        for neg in _NEG_MULTI:
            for mid in ("营业执照", "第3页", "盖章处"):
                text = f"经核查，{neg}{mid}{kw}。"
                matched = match_symptom(table_for(rule, item), text)
                assert kw in matched.match, (rule, item, neg, mid, kw, matched)
                if kw not in _TOPIC_NOUNS:                             # 话题名词不拿来认问题措辞
                    assert has_issue_phrase(text), (rule, item, neg, mid, kw)
                checked += 1
    assert checked > 1500


def test_single_char_negator_only_applies_to_affirmative_keywords():
    """单字「未 / 无 / 不」：对「遗漏 / 失效 / 空白」是否定；对「未提供 / 不符合」不是（那是别的词或双重否定）."""
    for neg in ("未", "无", "不"):
        assert "遗漏" not in match_symptom(table_for("A009", A009["集中"]), f"响应{neg}遗漏").match
        assert "失效" not in match_symptom(table_for("B001", B001["有效期"]), f"证书{neg}失效").match
        assert "空白" not in match_symptom(table_for("E001", E001["签字"]), f"表格{neg}空白").match
    # 本身以否定词开头的关键词：单字否定词紧挨着不算（「承诺函未提供」就是没提供）
    assert "未提供" in match_symptom(table_for("A009", A009["集中"]), "承诺函未提供").match
    assert "不符合" in match_symptom(table_for("B001", B001["图文"]), "内容不符合要求").match
    assert not match_symptom(table_for("B001", B001["图文"]), "无不符合要求").match       # 双重否定 = 没有不符合的


# ---------------------------------------------------------------------------
# 合规说明行：不是修改事项——按 minor 列出，不标待确认
# ---------------------------------------------------------------------------

_COMPLIANT_TITLE = "集中否决条款承诺函已全部响应，未发现不符合项"
_COMPLIANT_PROBLEM = ("集中列出的否决条款对应的承诺函/承诺书/申报表均已提供且逐条响应无遗漏，"
                      "响应表述明确为“满足”，落款单位名称、盖章、签字、日期齐全，电子发票佐证清晰可辨。")
_COMPLIANT_QUOTE = "未发现不符合项。集中列出的否决条款对应的承诺函/承诺书/申报表均已提供，逐条响应无遗漏"


def _crow(title=_COMPLIANT_TITLE, problem=_COMPLIANT_PROBLEM, quote=_COMPLIANT_QUOTE, **kw):
    kw.setdefault("severity", "major")
    confirm_reason = kw.pop("confirm_reason", None)
    row = _row("A009", A009["集中"], "", **kw)
    row.update(title=title, problem=problem, source_quote=quote)
    if confirm_reason is not None:
        row["confirm_reason"] = confirm_reason
    return row


def test_compliant_statement_row_is_minor_and_not_pending():
    """预发布任务 B 的真实行：以前被「遗漏」判成 critical；兜底处理又会标「待确认」."""
    row = _crow(severity="critical", pending=True, confirm_reason="旧理由")
    stats = apply_severity_table([row])
    assert row["severity"] == MINOR and row["severity_source"] == "compliant_statement"
    assert row["compliant_note"] is True and row["severity_before_table"] == CRITICAL
    assert row["needs_confirmation"] is False and row["confirm_reason"] is None
    assert stats["compliant_statement"] == 1 and stats["table"] == 0 and stats["table_unmatched"] == 0
    assert stats["confirm"] == 0 and stats["changed"] == 1
    # 标题末尾带句号、各检查项的合规标题都认
    for title in ("…未发现不符合项。", "资质证书均在有效期内，未发现任何异常。",
                  "签字盖章情况无不符合项", "营业执照信息不存在不符合项。"):
        row = _crow(title=title)
        apply_severity_table([row])
        assert row["severity_source"] == "compliant_statement", title


def test_compliant_title_with_real_issue_in_problem_stays_an_issue():
    # 问题描述里对上了判定表的措辞：按表
    row = _crow(problem="此前版本的投标文件缺失承诺函，现已补齐")
    apply_severity_table([row])
    assert row["severity"] == CRITICAL and row["severity_source"] == "table" and not row.get("compliant_note")
    # 问题描述里有转折 / 建议 / 待办，但措辞不在表里：表外待确认（不能当成合规说明放过去）
    for problem in ("各项材料齐全。但第 3 页承诺函落款处需补盖公章",
                    "各项材料齐全，仍建议补充电子签章以规避评审风险",
                    "除第 3 页外其余均已盖章"):
        row = _crow(problem=problem)
        apply_severity_table([row])
        assert row["severity_source"] == "table_unmatched" and row["needs_confirmation"] is True, problem
        assert not row.get("compliant_note")


def test_compliant_title_does_not_hide_issue_phrases_from_other_tables():
    """问题是别的表的措辞（本检查项的表里没有）：同样不是合规说明——按本表走，表外待确认、
    原等级保留（critical 不再降成 major）."""
    for rule, item, problem in [
        ("B001", B001["图文"], "第 7 页承诺函未按要求盖章"),          # 只在 A009 的表里
        ("E001", E001["公章"], "第 7 页承诺函未按要求盖章"),
        ("B001", B001["图文"], "投标函落款处未加盖公章"),              # 只在 E001 的表里
        ("B001", B001["图文"], "不满足招标文件要求，该重点项为废标项"),   # 「不满足」只在 B001 有效期的表里
        ("A009", A009["集中"], "营业执照已过期"),                      # 只在 B001 图片型的表里
    ]:
        row = _crow(problem=problem, quote="", severity="critical", key=f"{rule}-x")
        row.update(rule_code=rule, check_item=item)
        apply_severity_table([row])
        assert row["severity_source"] == "table_unmatched", (rule, problem, row)
        assert row["needs_confirmation"] is True and row["severity"] == CRITICAL and not row.get("compliant_note")
    # 这些措辞在本表里的：按表定级
    row = _crow(problem="第 7 页承诺函未按要求盖章")
    apply_severity_table([row])
    assert row["severity"] == CRITICAL and row["severity_source"] == "table"


def test_topic_nouns_do_not_block_a_compliant_statement():
    """话题名词（否决条款 / 废标项 / 加盖公章及财务章）在合规说明里本来就会出现：不算问题措辞."""
    for body in ("集中列出的否决条款对应的承诺函均已提供，逐条响应无遗漏",
                 "各项废标条款均已响应",
                 "落款处加盖了投标人公章及财务章，印章清晰"):
        assert not has_issue_phrase(body), body
    # 但它们在自己的表里照常参与匹配
    assert resolve_severity("E001", E001["公章"], "加盖的是合同章")["level"] == CRITICAL
    assert resolve_severity("C001", C001["响应"], "该情形构成废标")["level"] == CRITICAL


def test_compliant_title_ignores_requirement_text_in_quote():
    """引用里常是招标文件的要求原文（「未提供…的作否决处理」）：标题和问题描述都合规就算合规说明."""
    row = _crow(quote="招标文件第 12 页：未提供承诺函的作否决投标处理")
    apply_severity_table([row])
    assert row["severity_source"] == "compliant_statement" and row["severity"] == MINOR


def test_compliant_statement_needs_the_compliant_title_and_title_field():
    # 标题不是纯合规表述：哪怕全文只有被否定的关键词，也是表外待确认，不算合规说明
    row = _crow(title="承诺函均已提供且逐条响应无遗漏")
    apply_severity_table([row])
    assert row["severity_source"] == "table_unmatched" and row["needs_confirmation"] is True
    assert not row.get("compliant_note")
    # 没有标题字段（旧调用方 / 兜底生成的行）：一律不认
    row = _crow()
    row["title"] = ""
    apply_severity_table([row])
    assert row["severity_source"] == "table_unmatched"
    # 规则没有判定表：合规标题也不动它
    row = _row("D003", "证件有效期", "", severity="minor")
    row["title"] = "证件有效期检查结论（无过期情形）"
    apply_severity_table([row])
    assert row["severity"] == "minor" and row["severity_source"] == "llm" and not row.get("compliant_note")


_ISSUE_BODIES = [
    "各项材料齐全。但第 3 页承诺函落款处需补盖公章",
    "各项材料齐全，仍建议补充电子签章以规避评审风险",
    "除第 3 页外其余均已盖章",
    "此前版本缺失承诺函，现已补齐",
    "第 7 页承诺函未按要求盖章",
    "响应表述模糊，待确认",
    # 只在别的检查项的表里有的措辞：本表认不出，也不能当成合规说明
    "投标函落款处未加盖公章",
    "营业执照已过期，不符合资格要求",
    "不满足招标文件要求，该重点项为废标项",
]
_OK_BODIES = [
    "承诺函均已提供且逐条响应无遗漏，落款单位名称、盖章、签字、日期齐全",
    "各项证照均在有效期内，未过期，与投标人名称一致，未发现不一致",
    "签字均为手写，并非打印体；所盖印章为投标人公章，并非合同章",
    "证照清晰可辨，无模糊、无遮挡，材料完整",
]
_COMPLIANT_TITLES = [
    "集中否决条款承诺函已全部响应，未发现不符合项",
    "资格项证明材料齐全，未发现任何问题。",
    "签字盖章情况无不符合项",
    "营业执照信息不存在不符合项。",
]


def test_random_compliant_rows_follow_the_three_conditions():
    """随机拼「合规标题 × 问题描述 × 引用」：满足三个条件才是合规说明，且绝不以 critical 出现；
    不是合规说明的行里，critical 只能是表定的，或者表外保留的（必带待确认）."""
    rng = random.Random(20261129)
    compliant = pending = 0
    for i in range(1500):
        rule, item = rng.choice([("A009", A009["集中"]), ("B001", B001["图文"]), ("E001", E001["公章"])])
        title = rng.choice(_COMPLIANT_TITLES + ["承诺函响应情况核查", "签字盖章检查说明"])
        problem = rng.choice(_ISSUE_BODIES + _OK_BODIES)
        quote = rng.choice(["", _COMPLIANT_QUOTE, "招标文件：未提供承诺函的作否决投标处理"])
        row = _row(rule, item, "", severity=rng.choice(["critical", "major", "minor"]), key=f"c{i}")
        row.update(title=title, problem=problem, source_quote=quote)
        apply_severity_table([row])
        if row["severity_source"] == "compliant_statement":
            compliant += 1
            assert title in _COMPLIANT_TITLES and problem in _OK_BODIES, (title, problem, quote)
            assert row["severity"] == MINOR and row["needs_confirmation"] is False and row["compliant_note"] is True
        else:
            assert not row.get("compliant_note")
            if row["severity"] == CRITICAL:
                if row["severity_source"] == "table":
                    # 按表定的级；引用为空时，问题描述里必须确有对上的措辞
                    if not quote:
                        assert problem in _ISSUE_BODIES, (title, problem, row)
                else:
                    # 表外保留的 critical：必带待确认
                    assert row["severity_source"] == "table_unmatched" and row["needs_confirmation"] is True, (
                        title, problem, quote, row)
            if row["severity_source"] == "table_unmatched":
                pending += 1
                assert row["needs_confirmation"] is True
                assert title not in _COMPLIANT_TITLES or problem in _ISSUE_BODIES, (title, problem, quote)
    assert compliant > 100 and pending > 100


# ---------------------------------------------------------------------------
# 38 号复盘（2026-12-03 生产 7 个任务）P0-1 / P0-2
# 样例是 12-03 生产清单里的真实句式（单位名称、人名已去掉或替换）。
# ---------------------------------------------------------------------------

D003 = {"数量": "团队人员数量与证明材料完整性检查", "汇总": "团队（人员）得分检查结果汇总输出"}
C002 = {"图片": "项目负责人证明材料图片解析与信息核对", "汇总": "项目负责人检查结果汇总输出"}
A003_ITEM = "基本招标要求符合性检查"
D002_ITEM = "其他资质证书得分检查"


def _cut(sentence, limit=40):
    """拆分出来的行标题只留前 40 字（atomize 里 first_sentence(…, 40)），后面接省略号."""
    return sentence[:limit] + "…"


def _srow(rule, item, title, problem, quote="", *, severity="critical", inherited=False, key=None):
    row = _row(rule, item, "", severity=severity, inherited=inherited, key=key or f"{rule}-38")
    row.update(title=title, problem=problem, source_quote=quote)
    return row


# (规则, 检查项, 子代理给的等级, 标题, 问题描述, 引用)：标题本身就是在说这一项没问题。
# 以前这些行继承检查项的 critical（子代理给「无不符合项」的检查项也定了级），表外降级后才落到 major；
# 现在不论规则有没有判定表，都按 minor 列出、不待确认。
_NON_ISSUE_ROWS = [
    ("D003", D003["数量"], "major", "其余必备岗位人员数量与材料齐全",
     "其余必备岗位人员数量、岗位构成、材料种类均满足招标文件要求，未发现缺失或空白占位。",
     "其余必备岗位人员数量、岗位构成、材料种类均满足招标文件要求，未发现缺失或空白占位"),
    ("C001", C001["汇总"], "critical", "扣分情况汇总：★条款及否决条款未设扣分分值",
     "招标文件对★条款及醒目否决条款均未设置扣分分值，★条款为否决性实质性条款而非扣分项；"
     "技术评分规则中“无实质内容或完全无关该项得0分”属评分档位规则，不构成固定扣分值，总扣分0分。",
     "招标文件对 ★ 条款及上述醒目否决条款均未设置扣分分值"),
    ("C001", C001["汇总"], "critical", "无★▲*类重点项未响应",
     "招标文件全文不存在★、▲、*等特殊标识的重点项，无未响应项，无废标、无扣分。", ""),
    ("A003", A003_ITEM, "critical",
     "其余核查项（项目名称、项目编号、招标人名称全文一致性、报价有效期 90 日历天、服务期限 3 个月）均符合招标文件要求",
     "2. 其余核查项（项目名称、项目编号、招标人名称全文一致性、报价有效期 90 日历天、服务期限 3 个月、"
     "报价大小写一致性）均符合招标文件要求，不列为不符合项。",
     "2. 其余核查项（项目名称、项目编号、招标人名称全文一致性）均符合招标文件要求，不列为不符合项。"),
    ("C001", C001["响应"], "critical", "其余重点项经比对均符合要求",
     "检查项说明的结论性描述：其余重点项（营业执照、软件著作权、业绩合同、信誉截图等）经比对均符合要求，"
     "无未响应情形，无扣分项。",
     "其余重点项（营业执照、软件著作权、业绩合同、信誉截图）经比对均符合要求，无未响应情形"),
    ("D002", D002_ITEM, "minor", "信誉及业绩材料无不符合项",
     "信誉查询截图查询主体一致、结论为空（无失信），业绩数量与同类性均满足资格审查要求，其余无不符合项。",
     "其余无不符合项：信誉查询截图查询主体一致、结论为空（无失信），业绩数量与同类性均满足资格审查要求"),
    ("D002", D002_ITEM, "critical", "安全生产许可证等材料无不符合项",
     "安全生产许可证已提供、清晰可辨识、单位名称一致、许可范围与有效期符合要求，与平台查询截图一致；"
     "信用等级、知识产权证书因未设得分项不构成不符合项。",
     "无不符合项。安全生产许可证已提供、清晰可辨识、单位名称与投标人完全一致"),
    ("A008", "异常低价检查（如招标文件有要求）", "critical", "无不符合项",
     "无不符合项。投标报价未构成异常低价，招标文件亦未设置固定异常低价阈值或强制提交价格合理性说明的要求，"
     "无需提供价格合理性说明材料。",
     "无不符合项。投标报价未构成异常低价，招标文件亦未设置固定异常低价阈值"),
    ("A005", "投标人必填项完整性检查", "critical", "无不符合项", "无不符合项。", ""),
    ("C001", C001["汇总"], "critical",
     "招标文件全部★标识项均为否决型实质性要求，未设置任何★项扣分分值，故：★项扣分合计 = 0 分",
     "- 招标文件全部★标识项均为否决型实质性要求，未设置任何★项扣分分值，故：**★项扣分合计 = 0 分**。",
     "- 招标文件全部★标识项均为否决型实质性要求，未设置任何★项扣分分值，故：**★项扣分合计 = 0 分**。"),
    ("C001", C001["汇总"], "critical",
     "第三章技术评分标准中的“培训及考核管理（20分）、机构设置（20分）”等评分点未加★标识，不属本次重点项（加星项）扣分范畴",
     "- 第三章技术评分标准中的“培训及考核管理（20分）、机构设置（20分）、安全卫生措施（20分）”等评分点未加★标识，"
     "不属本次重点项（加星项）扣分范畴。",
     "- 第三章技术评分标准中的“培训及考核管理（20分）”等评分点未加★标识，不属本次重点项（加星项）扣分范畴。"),
    ("D003", D003["汇总"], "critical",
     "招标文件未设置按团队人员学历/职称/证书/业绩逐项打分的评分点，因此无可逐项扣分的团队人员得分项",
     "- 招标文件未设置按团队人员学历/职称/证书/业绩逐项打分的评分点，因此**无可逐项扣分的团队人员得分项**，"
     "扣分合计 0 分。",
     "- 招标文件未设置按团队人员学历/职称/证书/业绩逐项打分的评分点"),
    ("D003", D003["数量"], "critical", "总扣分：0 分", "全部岗位人员数量与材料均满足要求，总扣分 0 分。", ""),
]


@pytest.mark.parametrize("rule, item, severity, title, problem, quote", _NON_ISSUE_ROWS,
                         ids=[f"{i}-{t[:14]}" for i, (_, _, _, t, _, _) in enumerate(_NON_ISSUE_ROWS)])
def test_production_no_issue_statements_are_minor_for_rules_with_and_without_tables(
        rule, item, severity, title, problem, quote):
    """38 号 P0-1：守卫以前只对四条有判定表的规则生效，「其余…均符合」这类行在别的规则里照旧
    以 critical / major 列出。现在对全部规则认：minor、不待确认、severity_source=compliant_statement."""
    row = _srow(rule, item, title, problem, quote, severity=severity, inherited=severity != "minor")
    stats = apply_severity_table([row])
    assert row["severity_source"] == "compliant_statement", row
    assert row["severity"] == MINOR and row["compliant_note"] is True
    assert row["needs_confirmation"] is False and row["confirm_reason"] is None
    assert "severity_table_keyword" not in row
    if severity == MINOR:
        assert "severity_before_table" not in row
    else:
        assert row["severity_before_table"] == severity
    assert stats["compliant_statement"] == 1 and stats["table"] == 0 and stats["table_unmatched"] == 0


def test_truncated_title_judged_by_its_full_sentence():
    """拆分行的标题落库时只留前 40 字：看问题原文里以它开头的那一句的完整形式。别的句子不开脱."""
    long_title = ("其余信息（人员名称、证件编号、学历、职业资格证书名称与等级、救护证编号）在身份证、毕业证、"
                  "职业技能等级证书、查询截图、红十字会救护证之间及与明细表填报内容之间均一致，未发现问题")
    good = _srow("C002", C002["图片"], _cut(long_title), f"3. **{long_title}。**", f"3. {long_title}。",
                 severity="major", inherited=True)
    apply_severity_table([good])
    assert good["severity_source"] == "compliant_statement" and good["severity"] == MINOR
    # 同样这一句，问题描述里多了一个有问题的小句
    bad = _srow("C002", C002["图片"], _cut(long_title),
                f"3. {long_title}，但第 41 页毕业证编号与明细表填报内容不一致。", f"3. {long_title}",
                severity="major", inherited=True)
    apply_severity_table([bad])
    assert bad["severity_source"] == "inherited" and bad["severity"] == "major" and not bad.get("compliant_note")
    # 标题那一句说的是问题，问题描述里别的句子才说"其余均一致、总扣分 0 分"：不算无问题陈述
    issue = "第 41 页毕业证编号与明细表填报内容未保持一致，系照录时笔误所致，需核对更正。"
    other = _srow("C002", C002["图片"], _cut(issue), f"3. {issue}其余各项信息均一致，未发现问题，总扣分 0 分。",
                  f"3. {issue}", severity="major", inherited=True)
    apply_severity_table([other])
    assert other["severity_source"] == "inherited" and other["severity"] == "major" and not other.get("compliant_note")
    # 标题没截断（没有省略号）：问题描述不参与判定标题
    not_cut = _srow("D003", D003["数量"], "岗位人员材料核查情况",
                    "2. 其余核查项均符合招标文件要求，不列为不符合项。", "", severity="major", inherited=True)
    apply_severity_table([not_cut])
    assert not_cut["severity_source"] == "inherited" and not_cut["severity"] == "major"


def test_unanchored_no_issue_clause_needs_a_no_issue_subject():
    """命中在后半句时，句子得以无问题陈述的主语开头——问题挂了半句"总扣分 0 分"的不算."""
    cleared = "第三章评分标准中的培训考核等评分点未加★标识，不属本次重点项扣分范畴"
    row = _srow("C001", C001["响应"], cleared, f"{cleared}。", "", severity="critical")
    apply_severity_table([row])
    assert row["severity_source"] == "compliant_statement" and row["severity"] == MINOR
    for title in (
        "投标函未按要求填写落款，总扣分 0 分",                       # 主语是问题
        "其余评分点未加★标识但存在扣分项，总扣分 0 分",               # 命中之前有转折
        "报价表与投标函不一致，不属本次评分范畴",                     # 命中之前有问题措辞
        "投标函未按要求填写落款，不属于形式瑕疵范畴",                 # 说的是严重程度，不是范围
    ):
        row = _srow("E001", E001["完整"], title, f"{title}。", "", severity="critical")
        apply_severity_table([row])
        assert row["severity_source"] != "compliant_statement" and not row.get("compliant_note"), title
        assert row["severity"] == CRITICAL and row["needs_confirmation"] is True, row


# (规则, 检查项, 标题, 问题描述, 引用)：看着像「没问题」，其实不是——不能按合规陈述放过去
_LOOKS_CLEARED_ROWS = [
    # 汇总行自己没扣分，但点了废标风险的条数（它引用的那一项在别处，滤掉就没人看得见）
    ("C001", C001["汇总"], "总扣分：0 分",
     "- **总扣分：0 分；废标风险项：1 项**。", "- **总扣分：0 分；废标风险项：1 项**。"),
    ("C001", C001["汇总"], "本类重点项总扣分：0 分（无扣分项）",
     "- **本类重点项总扣分：0 分（无扣分项）；主要风险为否决风险 1 项（★2 承诺函）。**",
     "- **本类重点项总扣分：0 分（无扣分项）；主要风险为否决风险 1 项（★2 承诺函）。**"),
    # 标题像结论，正文承认一项废标风险，引用是修改建议
    ("C001", C001["汇总"], "总体结论除报价外均已响应",
     "除报价不含税金额超最高限价一项构成废标风险外，重点项/否决项要求均已响应且材料齐备，本类别无扣分项，"
     "总扣分0分。",
     "建议在递交前优先修正不含税报价，以消除唯一的废标风险点"),
    ("C002", C002["汇总"], "总体结论：未废标但需澄清补正",
     "未达到废标条件，但存在响应不足与扣分风险，建议澄清补正。",
     "结论：未达到废标条件，但存在响应不足与扣分风险，建议澄清补正。"),
    # 真有空白栏（规则没有判定表）
    ("D003", D003["数量"], "部分人员证明材料表格栏空白占位",
     "序号 58 健康证证号空白、序号 95 毕业证证号空白、序号 79 未填写健康证信息、序号 69 未提供面点师类"
     "资格证明记录；序号 58 的健康证因图片未逐一识别仅判定为无法确认。",
     "部分人员证明材料表格栏空白占位"),
    # 「不属于形式瑕疵范畴」是在说严重（不是小毛病），不是"不在检查范围内"
    ("E001", E001["完整"], "投标函未按要求填写落款，不属于形式瑕疵范畴",
     "投标函未按要求填写落款，不属于形式瑕疵范畴，构成废标风险。",
     "投标函未按要求填写落款，不属于形式瑕疵范畴"),
]


def test_rows_that_only_look_cleared_stay_in_the_checklist():
    for rule, item, title, problem, quote in _LOOKS_CLEARED_ROWS:
        row = _srow(rule, item, title, problem, quote, severity="minor" if rule == "D003" else "critical")
        apply_severity_table([row])
        assert row["severity_source"] != "compliant_statement" and not row.get("compliant_note"), row
        if rule == "D003":
            assert row["severity"] == MINOR and row["severity_source"] == "llm", row
        elif rule == "C002":
            # C002 没有判定表：等级照旧（critical），不标合规陈述
            assert row["severity"] == CRITICAL and row["severity_source"] == "llm", row
        else:
            # 只做人工确认的检查项：表外、封顶 major、待确认；E001 的保留 critical、待确认
            assert row["severity_source"] == "table_unmatched" and row["needs_confirmation"] is True, row
            assert row["severity"] == (CRITICAL if rule == "E001" else MAJOR) and "判定表" in row["confirm_reason"]


_PRODUCTION_NO_ISSUE_BODIES = [
    "其余重点项经比对均符合要求，无未响应情形，无扣分项",
    "其余必备岗位人员数量、岗位构成、材料种类均满足招标文件要求，未发现缺失或空白占位",
    "2. 其余核查项均符合招标文件要求，不列为不符合项",
    "信用等级、知识产权证书因未设得分项不构成不符合项",
    "重点项/否决项要求均已响应且材料齐备，不存在未响应情形",
    "逐项比对后无不一致情形，也未发现遗漏",
    "安全生产许可证已提供、清晰可辨识、单位名称一致、许可范围与有效期符合要求",
]


@pytest.mark.parametrize("text", _PRODUCTION_NO_ISSUE_BODIES)
def test_no_issue_bodies_have_no_issue_phrase(text):
    """否定词紧挨着关键词（或隔一两个衬字）的，不算问题措辞；「无未响应」「不存在未响应」这种
    「否定词 + 否定前缀关键词」是双重否定，同样不算."""
    assert not has_issue_phrase(text), text


_PRODUCTION_ISSUE_BODIES = [
    "第 37 页项目负责人简历表存在空白占位字段",
    "投标担保形式与招标文件限定的“电汇”不一致，所附投标保函关键要素空白",
    "落款“承诺单位（盖章）”与“日期”两处均为空白",
    "投标文件未提供投标保证金缴纳凭证",
    "经营范围文字与营业执照扫描件表述不一致",
]


@pytest.mark.parametrize("text", _PRODUCTION_ISSUE_BODIES)
def test_production_issue_bodies_have_issue_phrase(text):
    assert has_issue_phrase(text), text


def _detail(rule, item, text):
    table = table_for(rule, item)
    return match_symptom_detail(table, text)


_POSITIVE = {
    "无未响应情形": "有未响应情形", "未发现缺失或空白占位": "存在缺失或空白占位",
    "不存在不一致情形": "存在不一致情形", "无扣分项": "有扣分项", "未见未加盖情形": "存在未加盖情形",
}


@pytest.mark.parametrize("rule, item, text, keyword", [
    ("A009", A009["集中"], "重点项/否决项要求均已响应，无未响应情形", "未响应"),
    ("A009", A009["集中"], "逐项比对后未发现缺失或空白占位", "缺失"),
    ("A009", A009["分散"], "业绩材料主体名称与投标人名称不存在不一致情形", "不一致"),
    ("B001", B001["图片"], "未发现缺失或空白占位", "缺失"),
    ("C001", C001["响应"], "其余重点项经比对均符合要求，无未响应情形，无扣分项", "扣分"),
    ("E001", E001["公章"], "各落款处均已加盖公章，未见未加盖情形", "未加盖"),
])
def test_production_negated_phrases_do_not_hit_the_table(rule, item, text, keyword):
    symptom, hit = _detail(rule, item, text)
    assert symptom.match == () and hit is None, (text, hit)           # 落到兜底行 = 没命中
    # 把否定词换成肯定的说法就命中，且记下是哪个词
    positive = re.sub("|".join(_POSITIVE), lambda m: _POSITIVE[m.group(0)], text)
    symptom, hit = _detail(rule, item, positive)
    assert symptom.match and hit == keyword, (positive, hit)


# ---------------------------------------------------------------------------
# 行内等级标签（P0-2②）
# ---------------------------------------------------------------------------


def test_inline_low_label_is_not_upgraded_by_the_table():
    """子代理在标题里写了「（轻微）」，判定表的"不一致"却把它升成 critical（12-03 生产 4 行）.
    现在以行里的标签为准，不往上调；命中的词照记，方便以后调表."""
    row = _srow("B001", B001["图文"],
                '经营范围文字与营业执照扫描件表述不一致（轻微）：第18页基本情况表经营范围填写"…',
                '2. **经营范围文字与营业执照扫描件表述不一致（轻微）**：第18页基本情况表经营范围填写'
                '"...工程测试检验..."，营业执照扫描件对应表述为"...工程试验检测..."；属照录文字偏差，'
                "不影响资格实质。",
                severity="major")
    stats = apply_severity_table([row])
    assert row["severity"] == MINOR and row["severity_source"] == "table_low_label"
    assert row["severity_table_keyword"] == "不一致" and row["severity_before_table"] == "major"
    assert row["needs_confirmation"] is False and stats["table_low_label"] == 1
    # 「2（轻微）：…未附缴纳凭证扫描件」「（轻微/形式缺项）未提供"分项报价表"」也是低标签
    for rule, item, title in [
        ("A009", A009["分散"], '2（轻微）：投标保证金章节仅以表格填写"已缴纳"，未附缴纳凭证扫描件'),
        ("C001", C001["响应"], '（轻微/形式缺项）未提供"分项报价表"'),
        ("B001", B001["图文"], "（minor）资格证书扫描件未附查询截图"),
    ]:
        row = _srow(rule, item, title, f"{title}。", severity="critical")
        apply_severity_table([row])
        assert row["severity"] == MINOR and row["severity_source"] in ("table_low_label", "table_unmatched"), row
        assert "severity_table_keyword" in row


def test_inline_high_label_or_no_label_keeps_the_table_decision():
    # 「（重要）」不是低标签：照常按表（"不一致" → critical）
    row = _srow("A009", A009["分散"], "1（重要）：业绩及财务证明材料的主体名称与投标人名称不一致",
                "业绩及财务证明材料的主体名称与投标人名称不一致。", severity="major")
    apply_severity_table([row])
    assert row["severity"] == CRITICAL and row["severity_source"] == "table"
    assert row["severity_table_keyword"] == "不一致"
    # 没有标签的行不受影响
    row = _srow("E001", E001["公章"], "投标函落款处未加盖公章", "投标函落款处未加盖公章。", severity="minor")
    apply_severity_table([row])
    assert row["severity"] == CRITICAL and row["severity_source"] == "table" and row["severity_table_keyword"] == "未加盖"
    # 句子里的"轻微"不是标签
    row = _srow("B001", B001["图文"], "经营范围文字与营业执照扫描件存在轻微差异，表述不一致",
                "经营范围文字与营业执照扫描件表述不一致，差异轻微。", severity="major")
    apply_severity_table([row])
    assert row["severity"] == CRITICAL and row["severity_source"] == "table"
    # 标签只在问题描述里（整个检查项合成的一行里有好几条，其中一条写了「轻微」）：代表不了整行
    row = _srow("A009", A009["分散"], "投标文件存在以下问题",
                "1. 投标文件全文未见投标人公章\n2（轻微）：业绩材料与投标人名称不一致", severity="critical")
    apply_severity_table([row])
    assert row["severity"] == CRITICAL and row["severity_source"] == "table" and "severity_before_table" not in row
    # 标签写在这一句末尾、标题被截断没带上：看问题原文里以标题开头的那一句（表外行同样以标签为准）
    sentence = "技术文件第 30 页拟委任的项目负责人汇总表未按要求填写完整，项目负责人信息未汇总填报"
    row = _srow("C001", C001["响应"], _cut(sentence), f"2. {sentence}（严重程度：minor）。", "", severity="critical")
    apply_severity_table([row])
    assert (row["severity"], row["severity_source"], row["needs_confirmation"]) == (MINOR, "table_unmatched", True)
    assert row["severity_before_table"] == CRITICAL and "自带的等级标签是「一般」" in row["confirm_reason"]


# ---------------------------------------------------------------------------
# 表外行的待确认说明（P0-2③）
# ---------------------------------------------------------------------------


def test_unmatched_confirm_reason_says_what_was_kept():
    ITEM = "否决条款检查结果汇总输出"
    # 子代理判的就是列出的等级
    row, _ = _judge("A009", ITEM, "不含税投标总报价超过不含税最高限价", severity="critical")
    assert row["severity"] == MAJOR                                 # 汇总检查项封顶 major
    # 表外 critical（不封顶的检查项）保留 critical 并写明原因
    row, _ = _judge("A009", A009["集中"], "全文未见投标人公章", severity="critical")
    assert row["severity"] == CRITICAL and row["needs_confirmation"] is True
    assert row["confirm_reason"] == f"该问题不在「{A009['集中']}」的严重度判定表里，按子代理判定的「严重」保留；请人工核对其性质"
    # 只做人工确认的检查项封顶 major：写明「子代理判的」和「列出的」不是一档
    row, _ = _judge("C001", C001["汇总"], "汇总输出的格式与模板不一致", severity="critical")
    assert row["severity"] == MAJOR and row["severity_before_table"] == "critical"
    assert row["confirm_reason"] == (
        f"该问题不在「{C001['汇总']}」的严重度判定表里，子代理判定为「严重」，该检查项只做人工确认、"
        f"按「重要」列出；请人工核对其性质"
    )
    # 封顶只压上限：子代理本来就判 minor 的保持 minor
    row, _ = _judge("C001", C001["汇总"], "汇总输出的格式与模板不一致", severity="minor")
    assert row["severity"] == MINOR and "severity_before_table" not in row and row["needs_confirmation"] is True
    assert "按子代理判定的「一般」保留" in row["confirm_reason"]
    # 行文自带低标签：按标签列出，同样写明
    row = _srow("C001", C001["汇总"], "（轻微）汇总表格式与模板不一致", "汇总表格式与模板不一致（轻微）。",
                severity="critical")
    apply_severity_table([row])
    assert row["severity"] == MINOR and row["severity_source"] == "table_unmatched" and row["needs_confirmation"] is True
    assert row["confirm_reason"] == (
        f"该问题不在「{C001['汇总']}」的严重度判定表里，子代理判定为「严重」，但行文里自带的等级标签是「一般」，"
        f"按「一般」列出；请人工核对其性质"
    )
    # 表外的 critical 行全部待确认（性质检查：随机行里 critical 只能是表定的或带待确认的）
    rng = random.Random(20261203)
    for i in range(1500):
        rule, item = rng.choice([("A009", A009["集中"]), ("B001", B001["图文"]), ("E001", E001["公章"]),
                                 ("A009", A009["汇总"]), ("C001", C001["汇总"]), ("D003", D003["数量"])])
        title = rng.choice(["全文未见投标人公章", "不含税投标总报价超过不含税最高限价", "投标函落款处未加盖公章",
                            "其余重点项经比对均符合要求", "总扣分：0 分", "落款处印章的排版位置偏右上",
                            "项目负责人简历表存在空白占位字段", "业绩证明材料主体名称与投标人名称不一致（轻微）"])
        row = _row(rule, item, title, severity=rng.choice(["critical", "major", "minor"]), key=f"u{i}")
        apply_severity_table([row])
        if row["severity"] == CRITICAL:
            assert row["severity_source"] in ("table", "table_unmatched", "llm", "inherited"), row
            if row["severity_source"] == "table_unmatched":
                assert row["needs_confirmation"] is True and "判定表" in row["confirm_reason"], row


# ---------------------------------------------------------------------------
# 「已满足项」肯定式声明与元语言否定（39 号复盘，2026-12-04 生产 a4bb46a3）
# ---------------------------------------------------------------------------

def test_satisfied_note_statement_is_not_a_finding():
    """行文自己说「已满足项的补充说明，不单独计为不符合项」，判定表的"不符"却命中了
    这句元语言（a4bb46a3 A009-03-03：major 被升成 critical、进严重段）。
    现在：守卫认肯定式满足声明，"不单独计为不符合项"里的"不符"不算问题措辞."""
    title = "技术规范书已满足项补充说明"
    problem = ("该行为已满足项的补充说明，不单独计为不符合项：三项许可证齐全且在有效期内，"
               "保安员证与中级消防设施操作员证已按岗位提供，营业执照名称一致，"
               "第17项无行贿犯罪记录承诺已作出，审计报告齐备，响应有效期已声明满足要求。")
    row = _srow("A009", A009["分散"], title, problem, "补充说明（已满足项，不单独计为不符合项）")
    apply_severity_table([row])
    assert row["severity_source"] == "compliant_statement", row
    assert row["severity"] == MINOR and row.get("compliant_note") is True
    assert row["needs_confirmation"] is False and row["confirm_reason"] is None
    assert "severity_table_keyword" not in row


def test_satisfied_statement_minor_for_rule_without_table():
    """同类肯定式声明在没有判定表的规则里同样认（12-03 生产 8b8add78：major 列出）."""
    row = _srow("C002", "项目负责人数量与证明材料完整性检查", "★人员资格实质性要素已满足",
                "★人员资格条件要求表所列实质性要素均已满足：项目负责人数量1人、已填写具体信息、"
                "资质/业绩/社保要求均为无，无废标风险。", "", severity="major", inherited=True)
    apply_severity_table([row])
    assert row["severity_source"] == "compliant_statement" and row["severity"] == MINOR
    assert row["needs_confirmation"] is False


def test_table_keyword_inside_meta_phrase_does_not_match():
    """"不单独计为/不计为/不认定为 + 不符合"是行文在说这句话不是问题陈述，表关键词不命中."""
    symptom, hit = _detail("A009", A009["分散"], "该行已满足项的补充说明，不单独计为不符合项")
    assert symptom.match == () and hit is None, hit
    # 去掉元语言前缀，"不符"照旧命中
    symptom, hit = _detail("A009", A009["分散"], "该行内容与招标文件要求不符")
    assert symptom.match and hit == "不符", hit


@pytest.mark.parametrize("text", [
    "该行已满足项的补充说明，不单独计为不符合项",
    "此项不构成不符合项",
    "该说明不计为不符合项",
    "审查结果不认定为不符合项",
])
def test_meta_negation_phrases_are_not_issue_wording(text):
    assert not has_issue_phrase(text), text


def test_satisfied_title_with_real_issue_stays_a_finding():
    """标题带「已满足」但行文里有真实问题：照常按问题处理."""
    title = "投标函已满足盖章要求"
    problem = "但投标函与人员配置表的项目负责人填写不一致，且报价栏空白。"
    row = _srow("A009", A009["分散"], title, problem, "", severity="major")
    apply_severity_table([row])
    assert row["severity_source"] != "compliant_statement", row
    assert not row.get("compliant_note")
