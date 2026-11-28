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
    assert stats == {"table": 0, "table_unmatched": 0, "changed": 0, "capped": 0, "confirm": 0,
                     "llm": 1, "inherited": 0, "skipped": 0}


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
