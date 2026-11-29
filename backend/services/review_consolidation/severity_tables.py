"""严重度判定表（doc 33 的 3.3）：按「规则 + 检查项」把问题措辞映射到固定等级.

根因（复盘 P1）：64 个检查项里 56 个横跨 ≥3 个严重度，"签章缺失"667 条里待确认 310 /
critical 225 / major 119 / minor 13。严重度一直由各子代理的 LLM 自由判定——四份规则文档
里都没有 severity 口径（26 号事故的根因之一就是"定级无引导"），同一性质的问题在不同
任务被判成不同等级。

做法（26 号"负面断言必须封死例外口子"的同一原则）：

- 表里声明过的 symptom → 用表的等级，不允许模型自行升降（severity_source="table"）；
- 该检查项有表、但这条的措辞一个 symptom 都没对上 → needs_confirmation，**不允许自行
  升为 critical**（severity_source="table_unmatched"）；
- 该规则没有表 → 维持现状（模型判定 + 继承检查项等级，severity_source="llm"/"inherited"）。

等级口径（按后果定，与 26 号给 A011 定的口径一致）：

- critical：按招标文件的表述会直接导致否决 / 废标 / 无效，或属于典型废标情形
  （证照缺失 / 过期 / 伪造 / 主体不一致，关键位置未签章，否决条款未响应）；
- major：实质性不符合但通常扣分 / 澄清，或形式瑕疵；
- minor：轻微用字 / 格式差异，不影响有效性；
- needs_confirmation：现有代码里它是独立布尔字段 needs_confirmation（不是 severity 的取值）。
  "看不清 / 无法辨认"类问题统一为 major + 待确认——定 critical 过重、定 minor 过轻，
  也不沿用模型的原判（那正是口径不统一的来源）。

本模块只是数据 + 纯函数；接线见 atomize.apply_severity_table。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

# 开关在 config：review_severity_table_enabled（REVIEW_SEVERITY_TABLE_ENABLED），默认 True——
# 2026-11-29 用户看过口径说明后决定开启（此前默认 False，等业务口径确认）。读取点：pipeline._severity_table_step。

CRITICAL, MAJOR, MINOR = "critical", "major", "minor"
KEEP = "keep"                 # 严重度不动（保持模型 / 检查项给的等级）


@dataclass(frozen=True)
class Symptom:
    """一类问题的定级：match 是一组正则（多数是字面量），任一命中即匹配.

    level = critical / major / minor（按表定级）或 keep（严重度不动，只用于"只能人工确认"的
    检查项与兜底行）；confirm = 要人工核对（落到行上的 needs_confirmation）。
    """

    level: str
    match: tuple = ()          # 空 = 兜底行（前面的 symptom 都没命中时落到这里）
    confirm: bool = False


def _s(level: str, *match: str, confirm: bool = False) -> Symptom:
    assert level in (CRITICAL, MAJOR, MINOR, KEEP), level
    return Symptom(level=level, match=match, confirm=confirm)


def _catch_all() -> Symptom:
    """兜底行：前面的 symptom 都没命中 → 表外，一律待确认（由调用方保证不以 critical 出现）."""
    return _s(KEEP, confirm=True)


def _review_only(*match: str, max_severity: str = MAJOR) -> tuple[list[Symptom], str]:
    """一个"只能人工确认"的检查项：列出的措辞 → 待确认；没列出的 → 表外待确认.

    这类检查项（识别清单是否建全、汇总输出是否完整）的问题本身不是对投标文件的实质
    判定，模型给的 critical 不可信——整个检查项的严重度封顶在 max_severity。
    """
    return [_s(KEEP, *match, confirm=True), _catch_all()], max_severity


# ---------------------------------------------------------------------------
# 判定表：规则编码 → 检查项名 → ([Symptom…], 该检查项的严重度上限)
# 先匹配先得，顺序即优先级。检查项名取自 docs/rules-all 下各规则文档的「检查项名称」，
# 匹配时两边都做归一化。
# ---------------------------------------------------------------------------

_NO_CAP = CRITICAL

SEVERITY_TABLES: dict[str, dict[str, tuple[list[Symptom], str]]] = {
    # ------------------------------------------------------------------
    # A009 明确否决条款检查：本规则项项都对应否决条款，未响应 / 不满足即废标
    # ------------------------------------------------------------------
    "A009": {
        # 检查清单没建全 = 后面所有响应检查都不可信；这是对检查过程的评价，不是对投标文件的判定
        "招标文件否决条款识别与分类": _review_only("未完整识别", "遗漏重要否决", "未准确分类", "未形成清晰"),
        "集中列出否决条款的响应检查": (
            [_s(CRITICAL,
                "未提供", "未响应", "未按要求签署", "未按要求盖章", "未加盖", "未签章", "未签字",
                "仅响应", "遗漏", "响应表述模糊", "空白", "缺失"),
              _s(MAJOR, "无法确认", "待确认", "待核实", "未能确认", "无法核实", "不清晰", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
        "分散否决条款的响应检查": (
            [  # 证照主体 / 真伪问题：典型废标情形
                _s(CRITICAL,
                   "弄虚作假", "伪造", "冒用", "不一致", "不符", "未提供", "未响应", "已过期", "失效",
                   "不符合", "缺少", "缺失"),
                # 看不清 = 要人工核对原件才能定性
                _s(MAJOR, "模糊", "无法识别", "无法辨认", "不清晰", "无法确认", "待确认", "待核实", "未能确认",
                  confirm=True),
                _catch_all(),
            ],
            _NO_CAP,
        ),
        # 汇总行是对前面检查项的复述，不独立定级
        "否决条款检查结果汇总输出": _review_only("未完整", "未清晰", "缺少", "未给出", "不完整"),
    },
    # ------------------------------------------------------------------
    # B001 资格项检查：资格条件不满足 = 废标
    # ------------------------------------------------------------------
    "B001": {
        "资格项要求提取与确认": _review_only("未完整提取", "遗漏关键", "未明确"),
        "仅需图片型证明材料检查": (
            [_s(CRITICAL,
                "未提供", "无任何图片", "缺失", "空白占位", "不一致", "已过期", "失效", "不符合资格",
                "晚于", "早于", "伪造", "弄虚作假", "冒用"),
              _s(MAJOR, "模糊", "破损", "遮挡", "无法识别", "无法辨认", "无法确认", "待确认", "待核实",
                "未能确认", "未识别", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
        "图片+文字型证明材料检查": (
            [_s(CRITICAL,
                "未提供", "缺失", "未填写", "空缺", "遗漏", "不一致", "已过期", "失效", "不符合",
                "伪造", "弄虚作假", "冒用"),
              _s(MAJOR, "模糊", "破损", "遮挡", "无法识别", "无法辨认", "无法确认", "待确认", "待核实",
                "未能确认", "未识别", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
        "仅需文字型信息检查": (
            [_s(CRITICAL, "未填写", "空缺", "遗漏", "不一致", "不符合", "前后不一致", "弄虚作假"),
              _s(MAJOR, "无法确认", "待确认", "待核实", "未能确认", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
        "资格项有效期检查": (
            [_s(CRITICAL, "已失效", "过期", "失效", "早于", "晚于", "无法覆盖", "未完全覆盖", "不满足"),
              _s(MAJOR, "无法确认", "待确认", "待核实", "未能确认", "无法识别", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
    },
    # ------------------------------------------------------------------
    # C001 重点项（加星项）检查：重点项分"废标项"与"扣分项"，按结论里的判定词分
    # ------------------------------------------------------------------
    "C001": {
        "招标文件重点项识别与确认": _review_only("未完整识别", "遗漏", "未明确", "未准确记录"),
        "重点项响应情况检查": (
            [  # 明确写了废标 / 否决的 → critical；写了扣分的 → major
                _s(CRITICAL, "废标", "否决", "无效", "不予受理"),
                _s(MAJOR, r"扣\d", r"扣[一二三四五六七八九十0-9.]+分", "扣分", "失分"),
                # 既没说废标也没说扣分：判定标准没落到这一条上 → 表外，待确认且不许是 critical
                _catch_all(),
            ],
            _NO_CAP,
        ),
        "重点项检查结果汇总输出": _review_only("未完整", "未明确", "未准确", "不完整"),
    },
    # ------------------------------------------------------------------
    # E001 签字盖章检查：公章 / 签字缺失是典型废标情形；模糊 / 类型争议要人工确认
    # ------------------------------------------------------------------
    "E001": {
        "投标人公章检查": (
            [_s(MAJOR, "模糊", "无法辨认", "无法识别", "不清晰", "无法确认", "待确认", "待核实", "未能确认",
                confirm=True),
              _s(CRITICAL,
                 "未加盖", "未盖", "无公章", "无任何公章", "未提供", "空白", "缺失", "不一致", "伪造", "冒用",
                 "合同章", "财务章", "业务章", "部门章"),
              _catch_all()],
            _NO_CAP,
        ),
        "法定代表人或委托代理人签字检查": (
            [_s(MAJOR, "模糊", "无法辨认", "无法识别", "不清晰", "无法确认", "待确认", "待核实", "未能确认",
                confirm=True),
              _s(CRITICAL,
                 "空白", "未提供", "未签字", "无签字", "无手写签字", "打印", "不一致", "缺失", "伪造"),
              _catch_all()],
            _NO_CAP,
        ),
        "签字盖章完整性检查": (
            [_s(MAJOR, "模糊", "无法辨认", "无法识别", "不清晰", "无法确认", "待确认", "待核实", "未能确认",
                confirm=True),
              _s(CRITICAL,
                 "仅加盖", "仅有签字", "仅盖", "仅签", "只提供", "未加盖", "未签字", "遗漏", "部分遗漏",
                 "缺失", "不完整", "空白"),
              _catch_all()],
            _NO_CAP,
        ),
    },
}


# ---------------------------------------------------------------------------
# 匹配
# ---------------------------------------------------------------------------

def _norm(name: Any) -> str:
    """检查项名比对用的归一化：去掉全部非字母数字汉字（与 common.norm_name 同口径）."""
    return re.sub(r"[\W_]+", "", str(name or ""), flags=re.UNICODE)


def _rule_key(rule_code: Any) -> str:
    return str(rule_code or "").split(" ", 1)[0]


def _table_item_name(rule: str, check_item: Any) -> Optional[str]:
    """检查项名 → 判定表里的键名（完全相等优先；子代理改写标题首尾时按互为子串认）."""
    key = _norm(check_item)
    if not key:
        return None
    exact = [item for item in SEVERITY_TABLES[rule] if _norm(item) == key]
    if exact:
        return exact[0]
    loose = [
        item for item in SEVERITY_TABLES[rule]
        if min(len(_norm(item)), len(key)) >= 6 and (_norm(item) in key or key in _norm(item))
    ]
    return loose[0] if loose else None


_RANK = {MINOR: 1, MAJOR: 2, CRITICAL: 3}


@dataclass(frozen=True)
class SeverityTable:
    """一个检查项编译好的判定表."""

    rule: str
    check_item: str                                          # 判定表里的键名（规则文档里的检查项名）
    symptoms: tuple                                          # ((Symptom, 正则)…)，顺序即优先级
    max_severity: str = CRITICAL                             # 该检查项的严重度上限（"只能人工确认"的检查项为 major）

    def cap(self, severity: Any) -> str:
        """超过上限的降到上限（keep / 未知等级原样返回）."""
        s = str(severity or "")
        if s in _RANK and _RANK[s] > _RANK[self.max_severity]:
            return self.max_severity
        return s


def _compile(rule: str, check_item: str, table: tuple) -> SeverityTable:
    symptoms, max_severity = table
    assert symptoms[-1].match == (), f"{rule}/{check_item}：判定表必须以兜底行结尾"
    return SeverityTable(
        rule=rule, check_item=check_item, max_severity=max_severity,
        symptoms=tuple((s, re.compile("|".join(s.match)) if s.match else None) for s in symptoms),
    )


_COMPILED: dict[str, dict[str, SeverityTable]] = {
    rule: {item: _compile(rule, item, table) for item, table in items.items()}
    for rule, items in SEVERITY_TABLES.items()
}


def table_for(rule_code: Any, check_item: Any) -> Optional[SeverityTable]:
    """该规则 + 检查项的判定表；规则没有表、或表里没有这个检查项 → None（维持现状）."""
    rule = _rule_key(rule_code)
    if rule not in SEVERITY_TABLES:
        return None
    name = _table_item_name(rule, check_item)
    return _COMPILED[rule][name] if name else None


def match_symptom(table: SeverityTable, text_value: Any) -> Symptom:
    """文本按顺序匹配判定表的第一条 symptom.

    匹配文本 = 清单行的标题 + 问题 + 引用（调用方拼好传入），去掉 markdown 强调标记。
    表里最后一个 symptom 是兜底行（没有 match），所以总有返回。
    """
    blob = re.sub(r"[\*`_]+", "", str(text_value or ""))
    for s, pattern in table.symptoms:
        if pattern is None or pattern.search(blob):
            return s
    return table.symptoms[-1][0]                  # 理论上到不了：兜底行总在最后


def resolve_severity(rule_code: Any, check_item: Any, text_value: Any) -> dict:
    """按判定表给一条清单行定级；没有表返回 {source: None}（维持现状）.

    source：
    - "table"           对上了表里某条有措辞的 symptom：level 是表定的等级或是 "keep"（不动），
                        confirm 表示要人工核对；
    - "table_unmatched" 该检查项有表、措辞一条都没对上（落到兜底行）→ 待确认，且不许以 critical 出现。
    max_severity 是该检查项的严重度上限，两种来源都适用。
    """
    table = table_for(rule_code, check_item)
    if table is None:
        return {"matched": None, "level": None, "source": None}
    s = match_symptom(table, text_value)
    return {
        "matched": s,
        "level": s.level,
        "confirm": s.confirm,
        "source": "table" if s.match else "table_unmatched",
        "max_severity": table.max_severity,
    }


def severity_kinds(rule_code: Any, check_item: Any) -> list[str]:
    """该检查项判定表里声明了哪几种实质严重度（critical / major / minor）——验收用.

    needs_confirmation 是独立布尔字段、不是严重度取值，不计入；keep（不动）也不计。
    """
    table = table_for(rule_code, check_item)
    if table is None:
        return []
    return sorted(
        {s.level for s, _ in table.symptoms if s.match and s.level in _RANK} | {table.max_severity},
        key=_RANK.get,
    )
