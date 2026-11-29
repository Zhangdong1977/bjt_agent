"""严重度判定表（doc 33 的 3.3）单测.

纯函数，不依赖数据库与 LLM。覆盖：表命中 / 表存在但没对上 / 无表三条路径；A009 / B001 /
C001 / E001 各至少 3 条按规则文档反例构造的 symptom；"表外的不许自行升为 critical"；
同一检查项内实质严重度种类数 ≤2。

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
}
C001 = {"识别": "招标文件重点项识别与确认", "响应": "重点项响应情况检查", "汇总": "重点项检查结果汇总输出"}
E001 = {"公章": "投标人公章检查", "签字": "法定代表人或委托代理人签字检查", "完整": "签字盖章完整性检查"}
REVIEW_ONLY = {  # 只能人工确认的检查项：对检查过程 / 汇总的评价，不是对投标文件的实质判定
    ("A009", A009["识别"]), ("A009", A009["汇总"]), ("B001", B001["提取"]),
    ("C001", C001["识别"]), ("C001", C001["汇总"]),
}


def _judge(rule, item, text, *, severity="critical"):
    row = _row(rule, item, text, severity=severity)
    stats = apply_severity_table([row])
    return row, stats


# ---------------------------------------------------------------------------
# 判定表自身：检查项名与规则文档一致、结构、种类数
# ---------------------------------------------------------------------------

def test_table_check_item_names_match_rule_documents():
    """判定表的检查项名必须与 docs/rules-all 下规则文档的「检查项名称」逐字一致、顺序相同."""
    rule_files = {
        "A009": "A009 明确否决条款检查.md", "B001": "B001 资格项检查.md",
        "C001": "C001 重点项（加星项）检查.md", "E001": "E001 签字盖章检查.md",
    }
    rules_dir = Path(__file__).resolve().parents[2] / "docs" / "rules-all"
    for code, filename in rule_files.items():
        doc = (rules_dir / filename).read_text(encoding="utf-8")
        names = [m.group(1).strip() for m in re.finditer(r"检查项名称\s*\n\s*(.+)", doc)]
        assert names, f"{filename} 里没解析出检查项名称"
        assert list(SEVERITY_TABLES[code]) == names, (code, list(SEVERITY_TABLES[code]), names)


@pytest.mark.parametrize("rule", list(SEVERITY_TABLES))
def test_at_most_two_real_severity_kinds_per_check_item(rule):
    """验收判据：同一检查项内实质严重度种类数 ≤2（除非判定表本身定义了多种）."""
    for item in SEVERITY_TABLES[rule]:
        assert len(severity_kinds(rule, item)) <= 2, (rule, item, severity_kinds(rule, item))


def test_substantive_check_items_have_exactly_two_kinds():
    """10 个有实质定级的检查项：恰好两档 = critical（坐实的不符合）+ major（看不清 / 待核对 或 扣分项）.

    5 个"只能人工确认"的检查项：只有 major 一档。没有单档、没有三档。
    """
    kinds_by_item = {(r, i): severity_kinds(r, i) for r, items in SEVERITY_TABLES.items() for i in items}
    for key, kinds in kinds_by_item.items():
        expected = [MAJOR] if key in REVIEW_ONLY else [MAJOR, CRITICAL]
        assert kinds == expected, (key, kinds)
    assert sum(1 for k in kinds_by_item if k not in REVIEW_ONLY) == 10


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
                    sample = kw if re.escape(kw) == kw else "扣5分"      # 正则型关键词用示例文本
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


def test_table_exists_but_no_symptom_matches_never_stays_critical():
    """表外的 symptom 一律待确认，不允许自行升为 critical（26 号：封死例外口子）."""
    row, stats = _judge("E001", E001["公章"], "落款处印章的排版位置偏右上")     # 表里没有这种措辞
    assert row["needs_confirmation"] is True and "判定表" in row["confirm_reason"]
    assert row["severity"] == "major"                           # 原来是 critical → 降为 major
    assert row["severity_before_table"] == "critical"
    assert row["severity_source"] == "table_unmatched"
    assert stats["table_unmatched"] == 1 and stats["changed"] == 1 and stats["capped"] == 1
    # 原本是 major / minor 的：只标待确认，等级不动
    low, _ = _judge("E001", E001["公章"], "落款处印章的排版位置偏右上", severity="minor")
    assert low["severity"] == "minor" and low["needs_confirmation"] is True and "severity_before_table" not in low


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


def test_rule_without_table_keeps_llm_or_inherited_severity():
    llm = _row("A004", "投标函盖章", "投标函未加盖法人章", severity="major")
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
    assert stats == {"table": 0, "table_unmatched": 0, "compliant_statement": 0, "changed": 0, "capped": 0,
                     "confirm": 0, "llm": 1, "inherited": 0, "skipped": 0}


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
# 性质测试：表外的不许是 critical；种类数收敛
# ---------------------------------------------------------------------------

_WORDS = ["公章", "签字", "营业执照", "资质证书", "业绩", "承诺函", "财务报表", "目录", "标点", "格式",
          "未加盖", "未提供", "空白", "缺失", "模糊", "不一致", "过期", "排版", "字体", "行距", "页边距"]


def test_random_text_table_unmatched_is_never_critical():
    """随机拼出的措辞：只要表没认出来，就绝不能以 critical 出现，且必须标待确认."""
    rng = random.Random(2026)
    unmatched = matched = 0
    for _ in range(3000):
        rule = rng.choice(list(SEVERITY_TABLES))
        item = rng.choice(list(SEVERITY_TABLES[rule]))
        text = "".join(rng.choice(_WORDS) for _ in range(rng.randint(1, 4)))
        r = resolve_severity(rule, item, text)
        row, _ = _judge(rule, item, text, severity="critical")
        if r["source"] == "table_unmatched":
            unmatched += 1
            assert row["severity"] != CRITICAL and row["needs_confirmation"] is True, (rule, item, text)
        else:
            matched += 1
            assert row["severity_source"] == "table"
    assert unmatched > 100 and matched > 100                    # 两类都被随机覆盖到


def test_random_checklists_respect_declared_kinds_and_cap():
    """映射后的等级只有三种来路，且都不超过检查项上限：
    命中有实质定级的 symptom → 声明的等级；命中 keep（看不清 / 表外）→ 原等级（表外再封到 major）."""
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
    seen_kinds: dict = {}
    for r in rows:
        declared = set(severity_kinds(r["rule_code"], r["check_item"]))
        before = r.get("severity_before_table", r["severity"])
        cap = _COMPILED[r["rule_code"]][r["check_item"]].max_severity
        rank = {MINOR: 1, MAJOR: 2, CRITICAL: 3}
        if r["severity_source"] == "table" and r["severity"] != before:
            assert r["severity"] in declared, (r["rule_code"], r["check_item"], r["severity"], declared)  # 表定的
        else:
            expected = before
            if r["severity_source"] == "table_unmatched" and before == CRITICAL:
                expected = MAJOR                                         # 表外不许 critical
            expected = cap if rank[expected] > rank[cap] else expected  # 检查项上限
            assert r["severity"] == expected, (r["rule_code"], r["check_item"], before, r["severity"])
        assert rank[r["severity"]] <= rank[cap]
    # 每个检查项内出现的实质等级：表定档 ∪（表外 / keep 保留下来的原判，这些行必带待确认）
    seen_kinds: dict = {}
    pending_outside: dict = {}
    for r in rows:
        key = (r["rule_code"], r["check_item"])
        seen_kinds.setdefault(key, set()).add(r["severity"])
        if r["severity"] not in severity_kinds(*key):
            pending_outside.setdefault(key, 0)
            assert r["needs_confirmation"] is True, r          # 不在声明种类里的等级只能出现在待确认行
            pending_outside[key] += 1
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
    assert resolve_severity("A004", "投标函盖章", "未加盖公章")["source"] is None
    assert resolve_severity("E001", "完全不认识的检查项", "未加盖公章")["source"] is None
    r = resolve_severity("E001", E001["公章"], "未加盖公章")
    assert r["source"] == "table" and r["level"] == CRITICAL and r["confirm"] is False
    assert r["max_severity"] == CRITICAL
    # markdown 强调标记不影响匹配
    assert resolve_severity("E001", E001["公章"], "**未加盖**`公章`")["level"] == CRITICAL
    # 表外：level=keep、confirm=True、source=table_unmatched
    r = resolve_severity("E001", E001["公章"], "排版偏右上")
    assert r == {"matched": r["matched"], "level": KEEP, "confirm": True,
                 "source": "table_unmatched", "max_severity": CRITICAL}
    assert table_for("A004", "x") is None and table_for(None, None) is None


def test_check_item_name_tolerates_rewritten_title():
    """子代理偶尔改写标题首尾：互为子串且短的一方 ≥6 字时仍能对上表."""
    assert table_for("E001", "投标人公章检查") is table_for("E001", "投标人公章检查（完整）")
    assert table_for("E001", "") is None
    assert table_for("E001", "章") is None                             # 太短不冒认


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


def test_negator_before_any_keyword_is_never_a_hit():
    """多字否定词（可带衬字）紧挨着任何一个关键词：这个关键词都不算命中.

    否定词末字与关键词首字拼出了另一个关键词的（「均未」+「响应表述模糊」里的「未响应」）不算：
    那是拼出来的另一句话（「均未响应」本身就是没响应）。
    """
    checked = skipped = 0
    for rule, item, kw in _literal_keywords():
        for neg in _NEG_MULTI:
            for fill in _FILLERS:
                text = f"经核查，{neg}{fill}{kw}。"
                if any(k != kw and k in text and k not in kw for k in _table_keywords(rule, item)):
                    skipped += 1
                    continue
                matched = match_symptom(table_for(rule, item), text)
                assert kw not in matched.match, (rule, item, neg, fill, kw, matched)
                assert not has_issue_phrase(text), (rule, item, neg, fill, kw)
                checked += 1
    assert checked > 1500 and skipped < 500, (checked, skipped)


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
    """问题是别的表的措辞（本检查项的表里没有）：同样不是合规说明——按本表走，表外待确认、原等级保留."""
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
        assert row["needs_confirmation"] is True and row["severity"] == MAJOR and not row.get("compliant_note")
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
    """随机拼「合规标题 × 问题描述 × 引用」：满足三个条件才是合规说明，且绝不以 critical 出现."""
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
                # 只能是按表定的级（表外的不许 critical）；引用为空时，问题描述里必须确有对上的措辞
                assert row["severity_source"] == "table", (title, problem, quote, row)
                if not quote:
                    assert problem in _ISSUE_BODIES, (title, problem, row)
            if row["severity_source"] == "table_unmatched":
                pending += 1
                assert row["needs_confirmation"] is True
                assert title not in _COMPLIANT_TITLES or problem in _ISSUE_BODIES, (title, problem, quote)
    assert compliant > 100 and pending > 100
