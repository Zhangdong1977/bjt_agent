"""检查范围与要求覆盖对照表（2026-12-05 用户反馈 P1-7）.

用户看了总体报告不知道：这次检查对到了招标文件的哪些要求、哪些方面因为没勾选规则而没有人看。

- 检查范围（scope）：规则库里全部规则减去本次勾选的，就是"这次没有人看"的方面；
- 要求覆盖对照表（requirement_coverage）：程序把招标文件评标办法前附表（评审因素 / 评分因素表）里的
  评审因素逐条取出来，按关键词对到修改清单里的检查记录，给出每条的核对情况——
  - issue：清单里有针对这一条的不符合项（列出条数与最高等级，basis=row）；
  - ok：清单里有针对这一条的"已核对、无问题"陈述（basis=row），或者没有逐条的记录、但负责的规则
    这次查完了且没报出对得上的问题（basis=rule）；
  - unchecked：没人看——再分原因：负责的规则没勾选（unselected）/ 没有对应的检查规则（no_rule，
    如施工组织设计这类技术评分项）/ 负责的规则这次没查成（failed、running）。

对照是按关键词做的，只能当索引用：「有问题」以清单里的行为准；「ok」只说明负责的规则查过、没报问题，
不等于评标委员会一定判满足。纯函数、零 LLM；招标文件里找不到评审因素表就不出这张表。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Iterable, Optional

from backend.services.review_prechecks import _iter_tables, rule_code_of
from backend.utils.fs_encoding import decode_fs_name

logger = logging.getLogger(__name__)

_FACTOR_HEADER_RE = re.compile(r"评审因素|评分因素|评审内容|评分内容")
_STANDARD_HEADER_RE = re.compile(r"评审标准|评分标准|评审办法|评分办法")
# 条款号：至少两级（2.1.1 / 1.11）；后面不能紧跟数字或小数点（「10.5%」不是条款号）
_CLAUSE_PREFIX_RE = re.compile(r"^(\d{1,2}(?:\.\d{1,3}){1,4})(?![\d.%％])\s*(.*)$")
_SECTION_HEADING_RE = re.compile(r"^(.{2,24}?(?:评分标准|评审标准))")
# 评分项：评审因素名以「（15分）」结尾——它说的是什么就在这个名字里，评分标准正文里举的例子不算
_SCORE_FACTOR_RE = re.compile(r"[（(]\s*\d+(?:\.\d+)?\s*分\s*[)）]$")
# 分值构成这类说明行不是对投标文件的要求
_NOT_REQUIREMENT_RE = re.compile(r"分值构成|总分|分值设置|分值分配")
_FACTOR_MAX = 80
_STANDARD_MAX = 400
_WS_RE = re.compile(r"\s+")

STATUS_ISSUE, STATUS_OK, STATUS_UNCHECKED = "issue", "ok", "unchecked"
BASIS_ROW, BASIS_RULE = "row", "rule"
REASON_UNSELECTED, REASON_NO_RULE, REASON_FAILED, REASON_UNFINISHED = "unselected", "no_rule", "failed", "unfinished"
_SEVERITY_RANK = {"critical": 3, "major": 2, "minor": 1}

NOTE = (
    "程序按评审因素的关键词对照修改清单，只能当索引用：「有问题」以清单里的行为准；「未报问题」只说明"
    "负责的规则查过、没有报出问题，不等于评标时一定判满足。"
)

# 评审因素 / 评审标准里的关键词 → 负责检查的规则。顺序即列出顺序；一条要求可以对应多条规则
_CONCEPT_RULES: tuple[tuple["re.Pattern[str]", tuple[str, ...]], ...] = (
    (re.compile(r"投标总报价|总报价|投标报价|投标总价|报价唯一|招标控制价|控制价|拦标价|评标指标价|评标基准价|算术"), ("A004", "A008", "A009")),
    (re.compile(r"投标函"), ("A004",)),
    (re.compile(r"投标保证金|投标担保"), ("A003", "A007", "A009")),
    (re.compile(r"履约(?:担保|保证金|保函)"), ("A003", "A004")),
    (re.compile(r"投标有效期|有效期"), ("A003", "A004")),
    (re.compile(r"工期"), ("A003", "A004")),
    (re.compile(r"质量(?:标准|承诺|要求|目标)?|验收"), ("A003", "A004")),
    (re.compile(r"质保期|保修期|质量保修"), ("A003", "A004")),
    (re.compile(r"营业执照"), ("A005", "B001", "A011")),
    (re.compile(r"资质"), ("B001", "D002")),
    (re.compile(r"安全生产许可证"), ("B001",)),
    (re.compile(r"财务|审计|净资产|营业收入"), ("B001",)),
    (re.compile(r"业绩|类似项目"), ("B001", "D001")),
    (re.compile(r"项目经理"), ("B001", "C002")),
    (re.compile(r"技术负责人|其他人员|管理人员|项目机构|施工员|安全员|质量员|造价[工程师]*|资料员|材料员|"
                r"机械员|劳务员|标准员|人员配置"), ("B001", "D003")),
    (re.compile(r"社会保障|社保|养老保险"), ("B001", "C002", "D003")),
    (re.compile(r"信誉|失信|信用|违法|处罚|冻结|破产|停业"), ("B001", "A012")),
    (re.compile(r"农民工工资"), ("B001", "A012")),
    (re.compile(r"联合体"), ("A003", "A009")),
    (re.compile(r"分包|转包"), ("A009", "A012")),
    (re.compile(r"投标人名称|单位名称"), ("A011", "A004")),
    (re.compile(r"项目名称"), ("A011",)),
    (re.compile(r"招标编号|项目编号"), ("A011",)),
    (re.compile(r"电子签章|签章|签字|盖章|印章|电子签名"), ("E001",)),
    (re.compile(r"法定代表人身份证明|身份证明"), ("A005", "E001")),
    (re.compile(r"授权委托"), ("A006", "E001")),
    (re.compile(r"投标文件格式|格式|装订|份数|密封"), ("A001", "A002", "A009")),
    (re.compile(r"暗标"), ("A009", "A001", "A002")),
    (re.compile(r"否决|废标|无效"), ("A009",)),
    (re.compile(r"承诺|声明|廉洁"), ("A012",)),
    (re.compile(r"工程量清单"), ("A003", "A008")),
    (re.compile(r"技术标准"), ("A003",)),
    (re.compile(r"澄清|补正"), ("A009",)),
)


def _tidy(text: str) -> str:
    return _WS_RE.sub(" ", str(text or "").replace("**", "")).strip()


def _stem(name: str) -> str:
    return name[:-3] if name.lower().endswith(".md") else name


def _field(obj: Any, name: str) -> Any:
    """todo 行的字段：ORM 对象或 dict 都行."""
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _selected_rules(todos: Iterable[Any]) -> list[tuple[str, str]]:
    """本次勾选的规则（按勾选顺序去重）：[(编码, 名称)]."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for todo in todos or []:
        name = str(_field(todo, "rule_doc_name") or "")
        if not name:
            continue
        code = rule_code_of(name)
        if code not in seen:
            seen.add(code)
            out.append((code, _stem(name)))
    return out


# ---------------------------------------------------------------------------
# 检查范围
# ---------------------------------------------------------------------------

def list_rule_docs(rule_library_path: Any) -> list[dict]:
    """规则库目录下的全部规则文档：[{code, name}]（名称 = 去掉扩展名的文件名），按文件名排序."""
    if not rule_library_path:
        return []
    try:
        paths = sorted(Path(str(rule_library_path)).glob("*.md"), key=lambda p: decode_fs_name(p.name))
    except Exception as e:  # noqa: BLE001 — 列不了目录只是少一段范围说明
        logger.warning("[Coverage] cannot list rule library %s: %s", rule_library_path, e)
        return []
    return [{"code": rule_code_of(decode_fs_name(p.name)), "name": _stem(decode_fs_name(p.name))} for p in paths]


def build_scope(todos: Iterable[Any], rule_library_path: Any) -> dict:
    """本次勾选了哪些规则、哪些没勾选（没勾选的方面这次没有人看）.

    selected_rules 按勾选顺序；unselected_rules 按规则库里的文件名顺序。列不出规则库目录时
    （本地开发、路径不对）unselected 为空、total 按勾选数算。
    """
    selected_rules = _selected_rules(todos)
    seen = {code for code, _name in selected_rules}
    library = list_rule_docs(rule_library_path)
    return {
        "selected_rules": [{"code": code, "name": name} for code, name in selected_rules],
        "unselected_rules": [doc for doc in library if doc["code"] not in seen],
        "total_rules": len(library) if library else len(selected_rules),
    }


def rule_status_of(todos: Iterable[Any]) -> dict[str, str]:
    """规则编码 → 这次任务里它的检查状态（completed / failed / running / pending）；没勾选的不在里面."""
    out: dict[str, str] = {}
    for todo in todos or []:
        name = str(_field(todo, "rule_doc_name") or "")
        if name:
            out[rule_code_of(name)] = str(_field(todo, "status") or "")
    return out


# ---------------------------------------------------------------------------
# 评标办法前附表 → 评审因素
# ---------------------------------------------------------------------------

def extract_requirements(tender_text: str) -> list[dict]:
    """招标文件里带「评审因素 / 评审标准」表头的表格，逐行取成 {no, stage, factor, standard, line}.

    条款号 + 评审因素在同一格的（「2.2.3 商务部分评分标准（35分） | 投标总报价 | …」）把这一格当小节名；
    没有条款号的行沿用上一行的条款号与小节；只有一格、其余格全空的分组标题和整行备注不算；
    「分值构成」这类不是对投标文件的要求的说明行不算。
    """
    out: list[dict] = []
    for table in _iter_tables((tender_text or "").splitlines()):
        head_i = fcol = scol = None
        for i, (_ln, cells) in enumerate(table):
            fcol = next((j for j, c in enumerate(cells) if _FACTOR_HEADER_RE.search(c)), None)
            scol = next((j for j, c in enumerate(cells) if _STANDARD_HEADER_RE.search(c)), None)
            if fcol is not None and scol is not None and fcol != scol:
                head_i = i
                break
        if head_i is None:
            continue
        head_cells = table[head_i][1]
        ncols = len(head_cells)
        stage_col = 1 if ncols == 4 and fcol == 2 and scol == 3 else None
        # 表头第一格是「条款号」：条款号独占一列，没带条款号的行也按列取（两格的除外——那是合并过的续行）
        number_col = bool(re.search(r"条款号", head_cells[0] or ""))
        no, stage = "", ""
        for ln, raw_cells in table[head_i + 1:]:
            cells = [c.strip() for c in raw_cells]
            # 表格里再出现一遍表头（同一张表里分成几段）
            if any(_FACTOR_HEADER_RE.search(c) for c in cells) and any(_STANDARD_HEADER_RE.search(c) for c in cells):
                continue
            first = cells[0] if cells else ""
            values = [c for c in cells[1:] if c]
            m = _CLAUSE_PREFIX_RE.match(first)
            factor = standard = ""
            if m and (m.group(2).strip() or len(cells) > 2):
                no, rest = m.group(1), m.group(2).strip()
                if not rest:                                   # 条款号单独一格
                    factor = cells[fcol] if len(cells) > fcol else ""
                    standard = cells[scol] if len(cells) > scol else " ".join(values)
                    if stage_col is not None and len(cells) > stage_col and cells[stage_col]:
                        stage = _tidy(cells[stage_col])
                else:
                    heading = _SECTION_HEADING_RE.match(_tidy(rest))
                    if heading and values:                     # 条款号后面跟的是小节名，评审因素在后面几格
                        stage = heading.group(1)
                        factor = values[0]
                        standard = " ".join(x for x in (_tidy(rest)[heading.end():].strip(), *values[1:]) if x)
                    else:
                        factor, standard = rest, " ".join(values)
            elif number_col and len(cells) > scol and not m:   # 没带条款号，但各列都在
                factor, standard = cells[fcol], " ".join(c for c in cells[scol:] if c)
            elif len(values) == 1 and not m:                   # 续行：评审因素 | 评审标准
                factor, standard = first, values[0]
            factor, standard = _tidy(factor), _tidy(standard)
            if not factor or _NOT_REQUIREMENT_RE.search(factor):
                continue
            if len(factor) > _FACTOR_MAX:
                factor = factor[:_FACTOR_MAX] + "…"
            out.append({
                "no": no, "stage": stage, "factor": factor, "standard": standard[:_STANDARD_MAX], "line": ln,
            })
    return out


def _concepts(factor: str, standard: str = "") -> list["re.Pattern[str]"]:
    """一条评审因素命中的概念（_CONCEPT_RULES 里的正则）.

    评分项（评审因素名以「（15分）」结尾）只看名字：评分标准正文里举的例子（「如工期紧张」）说的不是
    这一要求是什么。
    """
    text = factor if _SCORE_FACTOR_RE.search(factor or "") else f"{factor or ''} {standard or ''}"
    return [rx for rx, _codes in _CONCEPT_RULES if rx.search(text)]


def rules_for(factor: str, standard: str = "") -> tuple[list[str], list[str]]:
    """一条评审因素对应哪些规则、命中的是哪些词."""
    text = factor if _SCORE_FACTOR_RE.search(factor or "") else f"{factor or ''} {standard or ''}"
    codes: list[str] = []
    for rx, rule_codes in _CONCEPT_RULES:
        if rx.search(text):
            codes.extend(c for c in rule_codes if c not in codes)
    return codes, [rx.search(text).group(0) for rx in _concepts(factor, standard)]


def _row_text(row: dict) -> str:
    return " ".join(str(row.get(k) or "") for k in ("title", "problem", "basis", "source_quote", "check_item"))


def build_coverage(
    requirements: list[dict],
    rows: Iterable[dict],
    rule_status: dict[str, str],
) -> dict:
    """逐条评审因素对到清单里的检查记录。提示性行（其他观察 / 预检提示）不参与对照.

    rule_status：规则编码 → 检查状态（rule_status_of）；没勾选的规则不在里面。
    """
    items: list[dict] = []
    plain_rows = [r for r in (rows or []) if isinstance(r, dict) and not r.get("hint")]
    texts = [(r, _row_text(r)) for r in plain_rows]
    for req in requirements:
        codes, _hits = rules_for(req["factor"], req.get("standard") or "")
        # 按概念对记录：要求里写的是「投标总报价」，清单行里写「投标报价」也算同一件事
        concepts = _concepts(req["factor"], req.get("standard") or "")
        matched = [(r, rx) for r, body in texts if r.get("rule_code") in codes for rx in concepts if rx.search(body)]
        item = {
            "no": req["no"], "stage": req["stage"], "factor": req["factor"], "standard": req.get("standard", ""),
            "rules": codes, "status": STATUS_UNCHECKED, "basis": None, "reason": None,
            "issue_count": 0, "max_severity": None, "row_keys": [], "checked_by": [],
        }
        states = [rule_status[c] for c in codes if c in rule_status]
        item["unselected"] = [c for c in codes if c not in rule_status]
        if matched:
            # 一条清单行命中这条要求的几个关键词（「财务」「类似项目」写在同一行里是常事）只算一条
            issues = list({
                r.get("key") or id(r): r
                for r, _hit in matched if r.get("severity_source") != "compliant_statement"
            }.values())
            uniq = {r.get("key") or id(r): r for r, _hit in matched}
            item["checked_by"] = sorted({r["rule_code"] for r in uniq.values() if r.get("rule_code")})
            if issues:
                top = max(issues, key=lambda r: _SEVERITY_RANK.get(str(r.get("severity")), 0))
                item.update(
                    status=STATUS_ISSUE, basis=BASIS_ROW, issue_count=len(issues), max_severity=top.get("severity"),
                    row_keys=[r["key"] for r in issues if r.get("key")],
                )
            else:
                item.update(status=STATUS_OK, basis=BASIS_ROW,
                            row_keys=[r["key"] for r in uniq.values() if r.get("key")])
        elif not codes:
            item["reason"] = REASON_NO_RULE
        elif not states:
            item["reason"] = REASON_UNSELECTED
        elif "completed" in states:
            item.update(status=STATUS_OK, basis=BASIS_RULE)      # 负责的规则查完了、没报出对得上的问题
        elif all(s == "failed" for s in states):
            item["reason"] = REASON_FAILED
        else:
            item["reason"] = REASON_UNFINISHED
        items.append(item)

    def count(status: str, reason: Optional[str] = None) -> int:
        return sum(1 for it in items if it["status"] == status and (reason is None or it["reason"] == reason))

    return {
        "source": "评标办法前附表",
        "summary": {
            "total": len(items),
            "issue": count(STATUS_ISSUE),
            "ok": count(STATUS_OK),
            "unchecked": count(STATUS_UNCHECKED),
            "unselected": count(STATUS_UNCHECKED, REASON_UNSELECTED),
            "no_rule": count(STATUS_UNCHECKED, REASON_NO_RULE),
            "failed": count(STATUS_UNCHECKED, REASON_FAILED) + count(STATUS_UNCHECKED, REASON_UNFINISHED),
        },
        "items": items,
        "note": NOTE,
    }


_SEVERITY_CN = {"critical": "严重", "major": "重要", "minor": "一般"}
_UNCHECKED_LABELS = {
    REASON_UNSELECTED: "未检查：规则未勾选",
    REASON_NO_RULE: "无对应检查规则",
    REASON_FAILED: "未检查：规则未查成",
    REASON_UNFINISHED: "未检查：规则未查完",
}


def status_label(item: dict) -> str:
    """核对情况的显示文字（PDF 与前端用同一套说法）."""
    status = item.get("status")
    if status == STATUS_ISSUE:
        sev = _SEVERITY_CN.get(str(item.get("max_severity") or ""), "")
        text = f"有问题 {item.get('issue_count') or 0} 条"
        return f"{text}（最高 {sev}）" if sev else text
    if status == STATUS_OK:
        return "已核对，未报问题" if item.get("basis") == BASIS_ROW else "规则已查，未报问题"
    return _UNCHECKED_LABELS.get(item.get("reason"), "未检查")


def build_scope_and_coverage(
    todos: Iterable[Any],
    rows: Iterable[dict],
    tender_docs: Iterable[Any],
    rule_library_path: Any,
) -> tuple[dict, Optional[dict]]:
    """总报告里的两块：检查范围、要求覆盖对照表（招标文件里没有评审因素表时为 None）."""
    todos = list(todos or [])
    scope = build_scope(todos, rule_library_path)
    requirements: list[dict] = []
    for doc in tender_docs or []:
        path = doc[2] if isinstance(doc, (tuple, list)) and len(doc) > 2 else getattr(doc, "parsed_markdown_path", None)
        if not path:
            continue
        try:
            requirements.extend(extract_requirements(Path(str(path)).read_text(encoding="utf-8", errors="replace")))
        except Exception as e:  # noqa: BLE001 — 读不了这份招标文件只是少它的评审因素
            logger.warning("[Coverage] cannot read tender doc for coverage table: %s", e)
    if not requirements:
        return scope, None
    return scope, build_coverage(requirements, rows, rule_status_of(todos))
