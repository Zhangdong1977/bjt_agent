"""D 跨子代理矛盾调和（doc 33 的 3.2；复盘 P0 #5）.

同一个事实被不同子代理下出相反结论：任务 a0417208 里 A009 只识别了 3 张营业执照里的
1 张（关联公司的），判"投标人名称与营业执照不一致、弄虚作假、废标风险极高"；同任务的
B001 / C001 / A004 识别了全部 3 张，结论相反。B 归组只处理"同一问题被重复报出"，
不处理"同一事实的相反结论"，所以在 B 之后加这一步。

两条防线，都是确定性代码、零 LLM：

1. 预检（find_conflicts / apply_conflicts）：对 critical 且措辞含"弄虚作假 / 不一致 /
   伪造 / 冒用 / 与…不符"的证照类清单行，回查同任务其它大类的结论里有没有
   "同一主体 + 同一属性"的肯定性结论；有就把指控行降为 major + 待确认。
2. 图片取证门禁（check_image_evidence）：这类指控若是建立在"该位置上的同类图片只识别了
   一部分"的取证之上，同样只能判待确认（25 号"硬门禁"的同款做法）。

宁可漏调和、不可乱降级：主体、属性、相反结论三者必须同时成立才动一行；任何一行
读不懂就不动它。全部是纯函数，取数与编排见 pipeline。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from backend.services.review_consolidation.common import get, text

# ---------------------------------------------------------------------------
# 词表
# ---------------------------------------------------------------------------

# 触发预检的指控措辞（出现在 critical 行的标题 / 问题 / 引用里）
ACCUSATION_RE = re.compile(r"弄虚作假|不一致|伪造|冒用|与.{0,12}不符")
# 属性类别 → 该类属性的词。顺序即优先级（"营业执照"比泛泛的"证书"更具体）
ATTRIBUTE_RES: tuple[tuple[str, re.Pattern], ...] = (
    ("营业执照", re.compile(r"营业执照|法人执照|执照")),
    ("资质", re.compile(r"资质|安全生产许可证|许可证")),
    ("业绩", re.compile(r"业绩|中标通知|中标公示|合同")),
    ("证书", re.compile(r"证书|认证")),
)
# 反证方的肯定性表述——合规结论里才会出现的措辞
AFFIRM_RE = re.compile(r"一致|相符|齐全|无误|符合要求|吻合|相同|均为|确为")
# 否定性表述：同一段里既有肯定词又有否定词（"营业执照与资质证书一致，但与投标函不一致"）时不算肯定结论
NEGATE_RE = re.compile(r"不一致|不相符|不符|缺失|缺少|未提供|过期|失效|伪造|弄虚作假")
# 主体：公司 / 单位名
_SUBJECT_RE = re.compile(
    r"[\u4e00-\u9fa5A-Za-z0-9（）()·]{2,30}?(?:有限责任公司|股份有限公司|有限公司|集团公司|集团|研究院|事务所|中心|医院|学校)"
)
# 抽主体时从最左边截掉的关系词（"投标人XX有限公司" → "XX有限公司"）
_SUBJECT_LEAD_RE = re.compile(
    r"^(?:投标人|供应商|被授权人|授权代表|关联公司|关联方|中标人|候选人|上述|该|本公司|与|和|及|为|系|非|不是|系为)+"
)

CONFLICT_NOTE = "{rule}：{title} 与 {rules} 的结论相反，已降为重要并待人工确认"
CONFLICT_CONFIRM_REASON = (
    "本条的指控对象（{subject} 的{attribute}）在 {rules} 的结论里是合规的；"
    "请人工核对全部同类证照原件后再确认是否确实不一致"
)


# ---------------------------------------------------------------------------
# 抽取
# ---------------------------------------------------------------------------

def _joined(*texts: Any) -> str:
    return "\n".join(str(t or "") for t in texts)


def extract_subjects(*texts: Any) -> set[str]:
    """从文本里抽主体（公司 / 单位名），去 markdown 强调标记；抽不到返回空集合."""
    found: set[str] = set()
    for m in _SUBJECT_RE.finditer(_joined(*texts)):
        s = _SUBJECT_LEAD_RE.sub("", m.group(0))
        s = re.sub(r"[\s\*`_]+", "", s)
        if len(s) >= 4:
            found.add(s)
    return found


def extract_attributes(*texts: Any) -> list[str]:
    """从文本里抽属性类别名，按词表顺序去重."""
    blob = _joined(*texts)
    return [name for name, pat in ATTRIBUTE_RES if pat.search(blob)]


def _split_clauses(blob: str) -> list[str]:
    """把一段文本切成小句（句号 / 分号 / 换行 / 逗号），肯定性判断按小句做."""
    return [c for c in re.split(r"[。；;！？\n，,、]", blob) if c.strip()]


def _affirmed_facts(blob: str) -> set[tuple[str, str]]:
    """一段结论文本里被肯定下来的事实：(主体, 属性).

    按小句判断——小句里有肯定词、没有否定词，且同时出现主体与属性。"营业执照与投标函
    一致，但与资质证书不一致"这样的整句里，后半句是否定的，前半句单独成小句才算肯定。
    """
    facts: set[tuple[str, str]] = set()
    for clause in _split_clauses(blob):
        if not AFFIRM_RE.search(clause) or NEGATE_RE.search(clause):
            continue
        for s in extract_subjects(clause):
            for a in extract_attributes(clause):
                facts.add((s, a))
    return facts


# ---------------------------------------------------------------------------
# 证据
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Evidence:
    """其它大类的一条结论（合规或不合规），供回查."""

    rule_code: str
    check_item: str
    is_compliant: bool
    text: str

    @property
    def ref(self) -> str:
        """反证方的坐标：规则编码 + 检查项名（合规结论不在清单里，没有行键可指）."""
        return f"{self.rule_code}:{self.check_item}"


def _rule_code(name: Any) -> str:
    return (text(name) or "").split(" ", 1)[0].replace(".md", "")


def evidence_from_task(findings: list, todos: list) -> list[Evidence]:
    """同任务各大类的结论整理成证据.

    合规结论只存在于 todo.result.findings（review_results 只存不合规项），所以两个来源都收，
    按内容去重。只收本次跑成功的大类（status == completed）的合规结论——失败 / 中断的
    大类写出的"合规"不可信。
    """
    out: list[Evidence] = []
    seen: set[tuple] = set()

    def _add(rule_code: str, f: Any, trusted_compliant: bool) -> None:
        is_compliant = bool(get(f, "is_compliant"))
        if is_compliant and not trusted_compliant:
            return
        ev = Evidence(
            rule_code=rule_code,
            check_item=text(get(f, "check_item_name")) or "未命名检查项",
            is_compliant=is_compliant,
            text=_joined(get(f, "explanation"), get(f, "bid_content")),
        )
        key = (ev.rule_code, ev.check_item, ev.is_compliant, ev.text[:300])
        if key not in seen:
            seen.add(key)
            out.append(ev)

    for todo in todos or []:
        rule_code = _rule_code(get(todo, "rule_doc_name"))
        trusted = str(get(todo, "status") or "") == "completed"
        for f in get(get(todo, "result"), "findings") or []:
            if isinstance(f, dict):
                _add(rule_code, f, trusted_compliant=trusted)
    for f in findings or []:
        _add(_rule_code(get(f, "rule_doc_name")), f, trusted_compliant=True)
    return out


# ---------------------------------------------------------------------------
# 预检
# ---------------------------------------------------------------------------

@dataclass
class Conflict:
    """一条被调和的指控."""

    key: str                                               # 被降级的清单行键
    title: str                                             # 该行标题（写降级说明用）
    severity_before: str
    subject: str
    attribute: str
    witness_refs: list                                     # 反证方坐标 [Evidence.ref…]
    witness_rules: list                                    # 去重后的规则编码


@dataclass
class ConflictVerdict:
    conflicts: list[Conflict] = field(default_factory=list)
    skipped: int = 0                                       # 是指控但主体抽不到 / 没有反证的行数

    @property
    def demoted_keys(self) -> list[str]:
        return [c.key for c in self.conflicts]

    def notes(self) -> list[str]:
        """进 action_checklist.degraded 的说明（每条被调和的指控一句）."""
        return [
            CONFLICT_NOTE.format(
                rule=_key_rule(c.key), title=c.title, rules=" / ".join(c.witness_rules),
            )
            for c in self.conflicts
        ]


def _key_rule(key: str) -> str:
    return (key or "").split("-", 1)[0]


def _row_texts(row: dict) -> tuple:
    return (row.get("title"), row.get("problem"), row.get("source_quote"))


def is_accusation_row(row: dict) -> bool:
    """预检的触发方：清单主行 + critical + 指控措辞 + 明确针对某一类证照属性."""
    if not isinstance(row, dict) or row.get("severity") != "critical" or not row.get("group_primary", True):
        return False
    blob = _joined(*_row_texts(row))
    return bool(ACCUSATION_RE.search(blob)) and bool(extract_attributes(blob))


def find_conflicts(rows: list, evidence: list[Evidence]) -> ConflictVerdict:
    """指控行 vs 其它大类的肯定性结论：同一主体 + 同一属性 → 相反结论.

    反证必须同时满足：来自别的大类、是合规结论、小句里对该（主体, 属性）有肯定表述。
    主体抽不到的指控行不动——没法确认是不是同一主体，宁可不调和。
    """
    verdict = ConflictVerdict()
    # 每条证据里被肯定的 (主体, 属性)；非合规结论不算反证
    ev_facts = [(ev, _affirmed_facts(ev.text) if ev.is_compliant else set()) for ev in evidence or []]
    for row in rows or []:
        if not is_accusation_row(row):
            continue
        blob = _joined(*_row_texts(row))
        subjects = extract_subjects(blob)
        if not subjects:
            verdict.skipped += 1
            continue
        rule_code = row.get("rule_code") or _key_rule(row.get("key"))
        row_attrs = extract_attributes(blob)

        def _rank(fact: tuple[str, str]) -> tuple:
            # 指控自己点名的属性优先（"与营业执照不一致"就取营业执照，不取顺带提到的"证书"）
            return (row_attrs.index(fact[1]) if fact[1] in row_attrs else len(row_attrs), fact[0])

        hits = {
            fact
            for ev, facts in ev_facts
            if ev.rule_code != rule_code
            for fact in facts
            if fact[0] in subjects and fact[1] in row_attrs      # 主体与属性都要对上
        }
        if not hits:
            verdict.skipped += 1
            continue
        subject, attribute = min(hits, key=_rank)
        witnesses = [ev for ev, facts in ev_facts if ev.rule_code != rule_code and (subject, attribute) in facts]
        verdict.conflicts.append(Conflict(
            key=row.get("key") or "",
            title=text(row.get("title")),
            severity_before=row["severity"],
            subject=subject,
            attribute=attribute,
            witness_refs=list(dict.fromkeys(ev.ref for ev in witnesses)),
            witness_rules=sorted({ev.rule_code for ev in witnesses}),
        ))
    return verdict


def apply_conflicts(rows: list, verdict: ConflictVerdict) -> int:
    """就地应用预检结论：指控行降为 major + 待确认，记下原等级与反证方坐标；返回降级的行数.

    被降级的行保留 severity_before_conflict，前端 / 巡检可据此还原"这条原本是严重"。
    """
    by_key = {r.get("key"): r for r in rows or [] if isinstance(r, dict)}
    n = 0
    for c in verdict.conflicts:
        row = by_key.get(c.key)
        if row is None:
            continue
        row["severity_before_conflict"] = c.severity_before
        row["severity"] = "major"
        row["needs_confirmation"] = True
        row["confirm_reason"] = CONFLICT_CONFIRM_REASON.format(
            subject=c.subject, attribute=c.attribute, rules=" / ".join(c.witness_rules),
        )
        row["conflicts_with"] = list(c.witness_refs)
        n += 1
    return n


def reconcile(rows: list, evidence: list[Evidence]) -> ConflictVerdict:
    """预检 + 应用一步到位；任何异常都由调用方兜住（调和失败只是不降级）."""
    verdict = find_conflicts(rows, evidence)
    apply_conflicts(rows, verdict)
    return verdict


# ---------------------------------------------------------------------------
# 图片取证完整性门禁
# ---------------------------------------------------------------------------

# get_section_images 结果里每个图片一行：`  * [img_1] image_97.png — 标签`
_IMAGE_LINE_RE = re.compile(r"^\s*\*\s*\[[^\]]*\]\s*(\S+)", re.MULTILINE)


@dataclass
class ImageEvidenceVerdict:
    """图片取证是否完整."""

    complete: bool
    listed: int = 0                # get_section_images 列出的同类图片数（去重后的文件名数）
    recognized: int = 0            # 其中被 understand_image / get_image_ocr 识别过的数
    preannotated: int = 0          # 其中任务启动时做过预识别（OCR 打标）的数
    missing: list = field(default_factory=list)     # 列出了但既没识别、也没预识别的文件名
    reason: str = ""

    def __bool__(self) -> bool:
        return self.complete


def _tool_call_name(call: Any) -> str:
    return str(call.get("name") or "") if isinstance(call, dict) else ""


def _tool_call_args(call: Any) -> dict:
    raw = call.get("arguments") if isinstance(call, dict) else None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _basename(path: Any) -> str:
    return re.split(r"[\\/]", str(path or "").strip().strip("`'\""))[-1]


def check_image_evidence(
    tool_calls: list,
    *,
    prompt_hint: str = "",
    annotated: Any = None,
    row_text: str = "",
) -> ImageEvidenceVerdict:
    """图片取证完整性：get_section_images 列出的同类图片，是否都被看过.

    tool_calls 是该子代理（todo）按调用顺序排好的工具记录，每条形如
    ``{"name": ..., "arguments": {...}, "result": "<工具返回的文本>"}``（agent_steps 里的
    tool_calls 与 tool_results 按 id 对齐后的形态；见 pipeline.collect_tool_calls）。

    判定：
    - 没调用过 get_section_images，或它没列出图片 → complete（没有"列出了却没看"的图）；
    - 列出的每个图片文件名，要么被 understand_image / get_image_ocr 按路径识别过，要么与
      识别过的某张图同名（多章节重复列出同一张图只算一张），要么在任务启动时做过预识别
      （annotated：document_image_annotations 里状态为 ok、且有标签或 OCR 文本的图片名——
      预识别的标签和 OCR 文本已注入 get_section_images 的输出，子代理不调识图工具也看得到内容；
      decorative / failed 的图片没有注入内容，不算。38 号复盘：被门禁标出的 23 行，
      涉及的 169 张图预识别表里全有记录）；
    - 行文（row_text）里点名了图片文件的，只判这些图片——这一行说的是其中一张证照，
      不必把整章的图都识别一遍；
    - 仍有列出了却没看过的 → 不完整，missing 列出文件名。
    识别次数按**文件名集合**对账，不按裸计数——同一张图会在不同章节的列表里重复出现。
    """
    listed: set[str] = set()
    recognized: set[str] = set()
    preannotated: set[str] = {n for n in (annotated or ()) if n}
    listed_any = False
    for call in tool_calls or []:
        if not isinstance(call, dict):
            continue
        name = _tool_call_name(call)
        result = str(call.get("result") or "")
        if name == "get_section_images":
            names = [_basename(m) for m in _IMAGE_LINE_RE.findall(result)]
            if names:
                listed_any = True
                listed.update(n for n in names if n)
        elif name in ("understand_image", "get_image_ocr"):
            args = _tool_call_args(call)
            for key in ("image_path", "image_source", "path", "image_name", "filename"):
                n = _basename(args.get(key))
                if n and n != ".":
                    recognized.add(n)
                    break
    if not listed_any:
        return ImageEvidenceVerdict(complete=True, listed=0, recognized=len(recognized), reason="未列出章节图片")
    if row_text:
        named = {n for n in listed if n in row_text}
        if named:
            listed = named
    missing = sorted(listed - recognized - preannotated)
    return ImageEvidenceVerdict(
        complete=not missing,
        listed=len(listed),
        recognized=len(listed & recognized),
        preannotated=len(listed & preannotated),
        missing=missing,
        reason="" if not missing else f"章节图片清单里有 {len(missing)} 张同类图片未识别：" + "、".join(missing[:8]),
    )


# 开关在 config：review_image_evidence_gate_enabled（REVIEW_IMAGE_EVIDENCE_GATE_ENABLED），默认 True。
# 读取点：pipeline._image_gate_enabled。


def needs_image_gate(finding_text: str) -> bool:
    """这条结论是否属于"涉及与所附证照不一致"的判定（必须先看全同类图片才能下结论）."""
    return bool(ACCUSATION_RE.search(finding_text or "")) and bool(extract_attributes(finding_text))


def image_gate_reason(verdict: ImageEvidenceVerdict) -> str:
    return (
        f"取证不完整：{verdict.reason}。下结论前须先识别该位置上的全部同类图片；"
        f"在此之前只能判为待确认"
    )
