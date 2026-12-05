"""代码预检：审查开始前，程序对招标 / 投标文件解析结果做的确定性扫描（纯函数，零 LLM）.

2026-12-05 用户反馈：招标文件里有 9 处否决条款，A009 子代理只核对了 4 处；4.3.6 的「分包书面说明」
要求，子代理换了 14 种关键词都没搜到。靠模型自己想关键词去搜，覆盖面没有保证——程序先把"位置"
找出来交给它逐条核实：

- 否决条款穷举（scan_rejection_clauses → A009）：招标文件里所有"否决 / 废标 / 无效 / 拒收 / 不通过
  评审 / 不得参加投标"类条款——前附表的表格行、正文条款、条款下的子项，以及条款引用的前附表条目
  （「有一项不符合前附表 2.1.1、2.1.2、2.1.3 评审标准的，作否决投标处理」→ 把这三条下的全部评审因素
  带出来）；
- 其余扫描器（数值缺单位、财务表勾稽、必备声明缺失、近似重复段落、模板残留）见文件后半部分。

产出统一的"预检条目"：写进目标规则子代理的任务提示词（render_precheck_section）；子代理跑完后用
它的报告做覆盖核对——报告里没提到的条款兜底成一条「预检提示（未经 AI 确认）」明细
（fallback_findings），在清单里照常列出、待确认、不计涉废标。

程序只做定位，不下结论：每条都要求子代理核实，兜底行也一律"请人工确认"。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

PRECHECK_REJECTION = "rejection_clause"

# 写进提示词 / 明细的长度上限
_CLAUSE_TEXT_MAX = 420
_ITEM_TEXT_MAX = 220
_EXPAND_ITEM_MAX = 200
_PARA_WHOLE_MAX = 600
_MAX_CLAUSES = 40
_MAX_ITEMS = 16
_MAX_EXPAND_ITEMS = 40
_MAX_EXPAND_GROUPS = 6
_MAX_FALLBACKS_PER_RULE = 12
_SCAN_CHAR_LIMIT = 3_000_000

# ---------------------------------------------------------------------------
# 基础：条款号、章、行清洗
# ---------------------------------------------------------------------------

_NUM = r"\d{1,2}(?:\.\d{1,3}){1,4}"
# 条款号：至少两级（3.1.2 / 1.11 / 11.1），可带字母前缀（A3.4.1）。后面不能紧跟数量单位
# （「3.5 米」「10.5%」不是条款号）；「1.11分包」「3.6.4条」这类要认
_UNIT_TAIL = r"(?![\d.%％‰/×*万亿千百元角年月日天号次个米吨倍])"
_CLAUSE_NO = r"(?:[A-Z]{1,2})?" + _NUM
_CELL_CLAUSE_RE = re.compile(r"^" + _CLAUSE_NO + r"$")
_CELL_CLAUSE_SPLIT_RE = re.compile(r"^(" + _CLAUSE_NO + r")" + _UNIT_TAIL + r"(.*)$")
_LINE_CLAUSE_RE = re.compile(r"^(" + _CLAUSE_NO + r")" + _UNIT_TAIL + r"\s*(.*)$")

_CN_DIGIT = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_int(value: str) -> int:
    if value.isdigit():
        return int(value)
    if "十" in value:
        left, _, right = value.partition("十")
        return _CN_DIGIT.get(left, 1) * 10 + _CN_DIGIT.get(right, 0)
    return _CN_DIGIT.get(value, 0)


_CHAPTER_RE = re.compile(r"^第\s*([一二三四五六七八九十]{1,3}|\d{1,2})\s*章\s*(.*)$")
# 目录项：带链接、点线引导或结尾页码，不是章标题
_TOC_RE = re.compile(r"\]\(|[…\.]{4,}|\s\d{1,4}$")
# 这些章里的"无效 / 不合格 / 拒收 / 视为"说的是合同履行、材料设备、评标纪律，不是对投标的否决
_OUT_CHAPTER_RE = re.compile(
    r"合同条款|合同格式|合同文件|通用合同|专用合同|技术标准|技术规范|技术要求|技术条件|"
    r"工程量清单|图纸|清单计价|计量与支付"
)


def _clean(line: str) -> str:
    """去掉标题井号、引用符、加粗 / 下划线强调，两端留白."""
    s = line.strip()
    s = re.sub(r"^(?:#{1,6}|>)\s*", "", s)
    return s.replace("**", "").replace("__", "").strip()


def _chapter_heading(clean: str) -> Optional[tuple[int, str]]:
    """「第三章 评标办法（综合评估法）」→ (3, 评标办法（综合评估法）)；不是章标题返回 None."""
    if len(clean) > 60 or _TOC_RE.search(clean):
        return None
    m = _CHAPTER_RE.match(clean)
    if not m:
        return None
    title = m.group(2).strip().strip("*").strip()
    return _cn_int(m.group(1)), title


def _table_cells(clean: str) -> list[str]:
    s = clean[1:] if clean.startswith("|") else clean
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in re.split(r"(?<!\\)\|", s)]


_ITEM_RE = re.compile(r"^(?:[（(]\s*\d{1,2}\s*[)）]|\d{1,2}\s*[.、)）](?!\d)|[①-⑳]|[a-zA-Z]\s*[.、)）](?![a-zA-Z]))\s*")
_SEPARATOR_CELL_RE = re.compile(r"^:?-{2,}:?$")
_HEADING_WORD_RE = re.compile(r"前附表|附表|附件|补充|须知|办法|总则|程序|规则|编制要求|报送要求|其他内容|评审")
_TABLE_HEADING_RE = re.compile(r"前附表|附表|一览表|汇总表|明细表")
# 一行到此为止（句末标点、右括号、引号）：不是被拆开的半句
_LINE_CLOSED_RE = re.compile(r"[。；;！？!?：:）)」』”\"、\.]$")


def _is_bold_line(raw: str) -> bool:
    s = raw.strip()
    return len(s) > 4 and s.startswith("**") and s.endswith("**")


@dataclass
class _Rec:
    """解析后的一行：表格行或正文段落."""

    idx: int                                   # 起始行号（0 起）
    kind: str                                  # table | para
    chapter: int                               # 章序号；0 = 没识别到章
    chapter_title: str
    cells: list = field(default_factory=list)  # 表格单元格
    clause_no: str = ""                        # 行首 / 首格的条款号
    inherited_no: str = ""                     # 续行 / 无编号段落沿用的上级条款号
    label: str = ""                            # 条款名称 / 评审因素
    text: str = ""                             # 判定与展示用的正文
    is_item: bool = False                      # 正文里的列表子项（（1）/ 1. / ①）
    section: str = ""                          # 最近一个像小标题的短行（前附表名 / 附件名）
    explicit: bool = False                     # 条款号是这一行自己带的
    chapter_label: str = ""                    # 章标题原文，如「第三章 评标办法（综合评估法）」

    @property
    def number(self) -> str:
        return self.clause_no or self.inherited_no


def _merge_wrapped(lines: list[str]) -> list[tuple[int, str]]:
    """把被解析拆开的半句拼回去：句末没有标点的正文行与下一行相连.

    PDF 解析常把一句话拆成两行（加粗段各成一行：「…则不通过」/「初步审查。」）。标题、表格行、条款行、
    列表项不参与；下一行是标题 / 表格 / 条款 / 列表项时不拼。
    """
    out: list[tuple[int, str]] = []
    i, n = 0, len(lines)
    while i < n:
        start = i
        cur = lines[i]
        i += 1
        if not cur.strip():
            continue
        while True:
            c = _clean(cur)
            if (not c or c.startswith("|") or len(c) < 12 or _LINE_CLOSED_RE.search(c)
                    or _LINE_CLAUSE_RE.match(c) or _ITEM_RE.match(c) or _chapter_heading(c)
                    or (_is_bold_line(cur) and len(c) <= 20)):   # 整行加粗的短标题不是半句
                break
            j = i
            while j < n and not lines[j].strip():
                j += 1
            if j >= n:
                break
            nxt = lines[j]
            nc = _clean(nxt)
            # 下一行是整行加粗的短标题时不拼；「初步审查。」这种带句号的加粗尾巴是被拆开的半句，要拼
            nxt_is_heading = _is_bold_line(nxt) and len(nc) <= 20 and not re.search(r"[。；;！？!?]$", nc)
            if (not nc or nc.startswith("|") or _chapter_heading(nc) or _LINE_CLAUSE_RE.match(nc)
                    or _ITEM_RE.match(nc) or nxt_is_heading):
                break
            if len(c) + len(nc) > 800:
                break
            cur = cur.rstrip() + nxt.strip()
            i = j + 1
        out.append((start, cur))
    return out


def _parse_lines(lines: list[str]) -> tuple[list[_Rec], bool]:
    """逐行归类；返回 (记录, 是否识别到章标题)."""
    recs: list[_Rec] = []
    chapter_no, chapter_title, chapter_label = 0, "", ""
    seen_chapter = False
    para_ctx_no, para_ctx_dist = "", 10 ** 6    # 最近一个带条款号的正文段落
    section, section_age = "", 10 ** 6          # 最近一个像小标题的短行，及它距现在多少行
    group_no = ""                                # 当前表格里最近一个带条款号的行

    def _sec(*, numbered_para: bool = False) -> str:
        """这一行挂哪个小标题：离小标题太远的不挂；带条款号的正文段落只挂紧挨着的表格类小标题（前附表）。"""
        if section_age > 40:
            return ""
        if numbered_para and not (section_age <= 12 and _TABLE_HEADING_RE.search(section)):
            return ""
        return section

    for idx, raw in _merge_wrapped(lines):
        clean = _clean(raw)
        if not clean:
            continue
        chap = _chapter_heading(clean)
        if chap:
            chapter_no, chapter_title, chapter_label = chap[0], chap[1], clean
            seen_chapter = True
            section, section_age, group_no = "", 10 ** 6, ""
            para_ctx_no, para_ctx_dist = "", 10 ** 6    # 各章各自编号：上一章的条款号不沿用到下一章
            continue
        section_age += 1
        if clean.startswith("|"):
            cells = _table_cells(clean)
            if not any(cells) or all(not c or _SEPARATOR_CELL_RE.match(c) for c in cells):
                continue
            m = _CELL_CLAUSE_SPLIT_RE.match(cells[0])
            if m:
                group_no = m.group(1)
                rest = m.group(2).strip()
                if len(cells) >= 4:
                    # 四列前附表：条款号 | 评审阶段 | 评审因素 | 评审标准
                    factor = cells[2]
                    if 0 < len(factor) <= 30 and not re.search(r"[。；;，,]", factor):
                        label, body = " ".join(x for x in (rest, cells[1]) if x), f"{factor}：" + " ".join(
                            c for c in cells[3:] if c)
                    else:
                        label = " ".join(x for x in (rest, cells[1]) if x)
                        body = " ".join(c for c in cells[2:] if c)
                elif len(cells) == 3:
                    label = " ".join(x for x in (rest, cells[1]) if x)
                    body = " ".join(c for c in cells[2:] if c)
                else:                            # 两列：条款号 | 内容
                    label, body = rest, " ".join(c for c in cells[1:] if c)
                recs.append(_Rec(idx, "table", chapter_no, chapter_title, cells, group_no, "", label, body,
                                 chapter_label=chapter_label, section=_sec(), explicit=True))
            else:
                label = cells[0]
                body = " ".join(c for c in cells[1:] if c)
                recs.append(_Rec(idx, "table", chapter_no, chapter_title, cells, "", group_no, label, body,
                                 chapter_label=chapter_label, section=_sec()))
            para_ctx_dist += 1
            continue

        # 正文：表格被打断，续行的归属清零
        group_no = ""
        m = _LINE_CLAUSE_RE.match(clean)
        if m:
            recs.append(_Rec(idx, "para", chapter_no, chapter_title, clause_no=m.group(1), text=m.group(2).strip(),
                             chapter_label=chapter_label, section=_sec(numbered_para=True), explicit=True))
            para_ctx_no, para_ctx_dist = m.group(1), 0
            section, section_age = "", 10 ** 6     # 正文条款开始：前附表 / 附件的小标题不再往下带
            continue
        is_item = bool(_ITEM_RE.match(clean))
        body = _ITEM_RE.sub("", clean).strip() if is_item else clean
        inherited = para_ctx_no if para_ctx_dist <= 16 else ""
        recs.append(_Rec(idx, "para", chapter_no, chapter_title, inherited_no=inherited, text=body,
                         chapter_label=chapter_label, is_item=is_item, section=_sec()))
        if (not is_item and len(clean) <= 30 and not re.search(r"[，。；：:、,]", clean)
                and (_HEADING_WORD_RE.search(clean) or _is_bold_line(raw))):
            section, section_age = clean, 0
        para_ctx_dist += 1
    return recs, seen_chapter


# ---------------------------------------------------------------------------
# 触发判定：这句话是不是"对投标的否决 / 废标 / 无效 / 取消资格"
# ---------------------------------------------------------------------------

_SENT_SPLIT_RE = re.compile(r"[。；;！？!?|\n]")
_WS_RE = re.compile(r"\s+")

# 否定 / 除外：说了否决，但意思是"不否决"
_NEG_RE = re.compile(
    r"不作为(?:否决|废标|无效|拒收|不予受理)"
    r"|不作[^，。；]{0,24}(?:否决|废标|无效投标)"
    r"|不得作为(?:否决|废标|无效)[^，。；]{0,8}(?:依据|理由|条件|情形|处理)"
    r"|不(?:得|予|会|能)?(?:予以)?(?:否决|废标)(?!投标)"
    r"|免于(?:否决|废标)"
    r"|避免[^，。；]{0,30}(?:否决|废标|无效|拒收|撤回|撤销)"
    r"|防止[^，。；]{0,30}(?:否决|废标|无效|拒收)"
    r"|以免[^，。；]{0,30}(?:否决|废标|无效)"
    r"|不(?:属于|视为|算作|构成|认定为)[^，。；]{0,10}(?:否决|废标|无效|拒收)"
)
# 与否决投标无关：否决全部投标、其他主体（中标人 / 异议人 / 评标委员会成员）、投标文件格式里的
# 投标人自述（「贵方可取消我方中标资格」）
_EXCLUDE_RE = re.compile(
    r"否决所有投标|否决全部投标|所有投标被否决|投标被否决情况|有效投标不足|否决不合格投标|重新招标|否决全部"
    r"|是否(?:被)?否决"                                   # 「A3.4 判断投标是否被否决」是小标题
    r"|中标人(?:不能|未|不按|须|应|在)|履约保证金|履约担保|中标通知书|评标报告|中标候选人"
    r"|异议|投诉|索赔|仲裁|诉讼|评标委员会成员|退出评标"
    r"|(?:贵方|贵公司|贵单位|招标人|业主|甲方|发包人)(?:可|有权|可以|将)?取消[^，。；:：]{0,12}"
    r"(?:我方|我公司|我单位|本单位|中标人|中标资格)"
)
_TRIGGER_RE = re.compile(
    # 其投标将被否决 / 投标文件作无效投标处理 / 视为投标无效 / 投标报价…按无效标书处理
    r"(?:其|该)?投标(?:文件)?(?:将|将作|会|作|应|即|均|被|视为|按|予以|属|为|系)?(?:评标委员会)?[^，。；:：]{0,6}"
    r"(?:否决|废标|作废|无效|失效|拒收|不予受理|不予接受)"
    r"|作(?:否决|废标|无效|拒收|不予受理)[^，。；:：]{0,8}处理"
    r"|按(?:否决|废标|无效|拒收)[^，。；:：]{0,6}(?:处理|认定|对待)"
    r"|(?:否决|作废|拒收)(?:其|该)?投标"
    r"|取消[^，。；:：]{0,8}(?:投标|中标|评标|评审)资格|丧失[^，。；:：]{0,8}(?:投标|中标)资格"
    r"|(?:不具备|不具有|无)(?:本项目)?投标资格"
    r"|不得[^，。；:：]{0,10}(?:参加|参与)[^，。；:：]{0,10}(?:投标|本招标项目|本项目)"
    r"|不得存在(?:下列|以下|下述)(?:情形|情况)"
    r"|(?:有|存在)(?:下列|以下|下述)(?:情形|情况)之一[^，。；:：]{0,16}(?:不得|不能|不准|不予)[^，。；:：]{0,6}"
    r"(?:参加|参与)(?:投标|本招标项目|本项目)"
    r"|一票否决|直接否决"
    r"|视为(?:撤回|撤销|放弃|自动放弃)(?:其|该)?投标"
    r"|不再进入[^，。；:：]{0,12}(?:评审|评标)|(?:不得|不能|无法)进入[^，。；:：]{0,12}(?:评审|评标)"
    r"|不(?:能)?通过[^，。；:：]{0,8}(?:评审|审查)|不(?:予|进入)(?:详细评审|详评)"
    r"|不合格投标|投标无效|无效投标|无效标|废标|否决投标|否决其投标"
    r"|(?:投标文件|投标)[^，。；:：]{0,6}拒收|拒收[^，。；:：]{0,6}投标"
    r"|(?:投标文件|其投标|该投标)[^，。；:：]{0,6}(?:被)?拒绝|拒绝(?:其|该)?投标(?:文件)?"
    r"|(?:投标文件|投标)[^，。；:：]{0,6}不予受理"
    r"|不接受[^，。；:：]{0,6}(?:联合体|备选|串通)|(?:联合体投标|备选投标方案|备选方案)[^，。；:：]{0,4}(?:不接受|不允许)"
    r"|判定(?:为)?不合格|(?:予以|被|则)淘汰"
)
# 只能从投标文件之外判断的条款（递交 / 解密 / 开标环节）——列出但不要求核对
_PROC_RE = re.compile(
    r"解密|上传|传输|电子签名|加密|递交|送达|截止时间|开标|唱标|数字证书|逾期|迟到|出席|参加开标|准时参加|"
    r"密封|封套|邮寄|回执"
)
# 对投标文件内容的要求（有这些才是"可以从投标文件核对"的；单字的"须 / 应"不算——「响应」「供应」里都有）
_CONTENT_RE = re.compile(
    r"提供|提交|附上|加盖|签章|签字|填写|格式|扫描件|复印件|原件|证明|许可证|保证金|保函|声明|承诺|"
    r"报价|价格|有效期|工期|质量|资质|业绩|人员|财务|信誉|名称|一致|评审标准|装订|份数|暗标"
)
_REQUIRE_RE = re.compile(r"提供|提交|附|出具|填写|加盖|签章|编制|承诺书|声明|截图|扫描件|复印件|证明材料")
# 结果取决于评审过程中的行为：一律只说明、不兜底
_COND_STRONG_RE = re.compile(r"澄清|修正价格|不接受修正|低于成本|评标委员会认定|拒绝延长")
# 弄虚作假 / 串通这类：整条就是在说它时才算"有条件"；附带提到（"提供…承诺书（若弄虚作假取消资格）"）
# 仍是可核对的要求
_COND_WEAK_RE = re.compile(r"串通|弄虚作假|违法行为|裁定|仲裁|判决|复议")
_STAGE_RE = re.compile(r"形式评审|资格评审|响应性评审|初步评审|初步审查|符合性评审")
_INLINE_ITEM_SPLIT_RE = re.compile(r"(?=[（(]\d{1,2}[)）]|\d{1,2}[.、](?!\d))")
# 指代上一句的后果句：「否则，评标委员会将否决其投标」要连同上一句（要求本身）一起看
_ANAPHORA_RE = re.compile(
    r"^(?:否则|未按|上述|不按|不接受|逾期|不履行|违反|不遵守|不符合|不满足|未满足|未提供|未提交|凡|如有)"
)

_GENERIC_WORDS = {
    "评标委员会", "投标文件", "招标文件", "投标人", "评标办法", "评标", "评审", "投标", "招标人",
}
_PAD_HEAD_RE = re.compile(
    r"^(?:如果|若|凡是|因|由|对于|将|把|被|则|即|应|须|必须|没有|按照|依据|根据|规定|要求|该|其|之|所|处|如|在|中|上|"
    r"为|有|是|和|与|及|或|且|并|未|不|的|了|者|时|对|按|凡|经)+"
)
_PAD_TAIL_RE = re.compile(r"(?:的|地|了|者|在|中|上|内|后|前|和|与|及|或|且|并|是|为|有|之|所|时|则)+$")
_CJK_ONLY_RE = re.compile(r"^[\u4e00-\u9fff]+$")


def _sentences(text: str) -> list[tuple[int, int]]:
    """句子的 [起, 止) 区间（含句末标点；按 。；！？| 切）."""
    spans: list[tuple[int, int]] = []
    start = 0
    for m in _SENT_SPLIT_RE.finditer(text):
        if m.start() > start:
            spans.append((start, m.end()))
        start = m.end()
    if start < len(text):
        spans.append((start, len(text)))
    return spans


def _hit_sentences(text: str) -> list[tuple[int, int]]:
    """含触发词、且不属于否定 / 无关情形的句子区间."""
    out: list[tuple[int, int]] = []
    for a, b in _sentences(text or ""):
        s = _WS_RE.sub("", text[a:b])
        if len(s) < 4 or _EXCLUDE_RE.search(s) or _NEG_RE.search(s):
            continue
        if _TRIGGER_RE.search(s):
            out.append((a, b))
    return out


def _select_text(text: str) -> str:
    """命中的句子（指代上一句的后果句带上它的上一句）；没有命中返回空串."""
    text = text or ""
    hits = _hit_sentences(text)
    if not hits:
        return ""
    spans = _sentences(text)
    chosen: set = set()
    for a, b in hits:
        idx = next((k for k, (sa, _) in enumerate(spans) if sa == a), None)
        if idx is None:
            continue
        chosen.add(idx)
        if idx > 0 and _ANAPHORA_RE.match(_ITEM_RE.sub("", text[a:b]).strip()):
            chosen.add(idx - 1)
    parts: list[str] = []
    prev_end = None
    for k in sorted(chosen):
        sa, sb = spans[k]
        if prev_end is not None and sa != prev_end:
            parts.append("…")
        parts.append(text[sa:sb])
        prev_end = sb
    return _cut("".join(parts), _CLAUSE_TEXT_MAX)


def _content_keys(text: str, limit: int = 4) -> list[str]:
    """从条款文字里取几个可作为"报告提过这条"依据的内容词组（纯中文、4～16 字、去掉首尾虚词）."""
    keys: list[str] = []
    for seg in re.split(r"[，。；;：:、,（）()「」“”\"'\s/｜|·]+", text or ""):
        seg = _PAD_TAIL_RE.sub("", _PAD_HEAD_RE.sub("", seg))
        if not (4 <= len(seg) <= 16) or not _CJK_ONLY_RE.match(seg) or seg in _GENERIC_WORDS:
            continue
        if len(seg) <= 8 and any(g in seg for g in ("评标委员会", "投标文件", "招标文件", "投标人", "评标办法")):
            continue
        if seg not in keys:
            keys.append(seg)
    keys.sort(key=len, reverse=True)
    return keys[:limit]


def _inline_items(text: str) -> list[str]:
    """子项与条款写在同一行（「…作废标处理：（1）…；（2）…」）：冒号后按编号切开."""
    m = re.search(r"[：:]\s*(?=[（(]\d{1,2}[)）]|\d{1,2}[.、](?!\d))", text or "")
    if not m:
        return []
    tail = text[m.end():].strip()
    if len(tail) < 8:
        return []
    items: list[str] = []
    for part in _INLINE_ITEM_SPLIT_RE.split(tail):
        part = part.strip().strip(";；。 ")
        if len(part) >= 4 and part not in items:
            items.append(part[:_ITEM_TEXT_MAX])
    return items[:_MAX_ITEMS]


def _cut(text: str, limit: int) -> str:
    s = " ".join((text or "").split())
    return s if len(s) <= limit else s[:limit] + "…"


# ---------------------------------------------------------------------------
# 否决条款穷举
# ---------------------------------------------------------------------------

def _ref_numbers(text: str) -> list[str]:
    """条款引用：「前附表2.1.1、2.1.2、2.1.3项」「第3.4.1项」「第 1.4.1 款」→ 条款号列表."""
    ref = r"(" + _CLAUSE_NO + r"(?:\s*[、,，和及与/]\s*" + _CLAUSE_NO + r")*)\s*[项条款号]"
    out: list[str] = []
    for m in re.finditer(ref, text or ""):
        for n in re.findall(_CLAUSE_NO, m.group(1)):
            if n not in out:
                out.append(n)
    return out


def _ends_with_colon(text: str) -> bool:
    return (text or "").rstrip().endswith(("：", ":"))


def _is_short_heading(text: str) -> bool:
    """列表子项之间夹着的下一条标题（「3.评标程序」）：短、没有标点."""
    return len(text) <= 8 and not re.search(r"[，。；：:、,（）()]", text)


def _shingles(text: str) -> set:
    s = re.sub(r"[^\u4e00-\u9fff]", "", text or "")
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _new_entry(rec: _Rec, text: str, source: str) -> dict:
    own = rec.clause_no
    no = own or rec.inherited_no
    return {
        "code": PRECHECK_REJECTION,
        "source": source,
        "line": rec.idx + 1,
        "chapter_no": rec.chapter,
        "chapter": rec.chapter_label,
        "section": rec.section,
        "clause_no": no,
        "own_no": own,
        "inherited": not own and bool(rec.inherited_no),
        "parent": "",
        "label": rec.label,
        "text": text,
        "flag_text": text,
        "items": [],
        "refs": [],
        "expanded": [],
        "match_keys": [],
        "procedural": False,
        "conditional": False,
        "fallback": False,
    }


def _expand_ref(ref: str, entry: dict, rows_by_no: dict, rows_any: dict, para_by_no: dict) -> Optional[dict]:
    """被引用的条款在前附表 / 正文里是什么：标题 + 下面的条目（续行 / 子项）.

    同一个条款号在文档里只有一处定义时直接用；有多处（各章各自编号）时取与引用它的那句话用词重合的，
    都对不上就不展开（只列条款号，交给子代理去查）。
    """
    by_chapter: dict = {}
    for r in rows_any.get(ref) or []:
        by_chapter.setdefault(r.chapter, []).append(r)
    for (ch, no) in para_by_no:
        if no == ref and ch not in by_chapter:
            by_chapter[ch] = []
    if not by_chapter:
        return None
    hint = " ".join(x for x in (entry.get("text") or "", entry.get("label") or "", *(entry.get("items") or [])) if x)
    hint_shingles = _shingles(hint)
    chapter_of_entry = entry.get("chapter_no") or 0

    def _score(ch: int) -> tuple:
        rows = by_chapter[ch]
        sample = " ".join((r.label or "") + (r.text or "")[:40] for r in rows[:2]) if rows else (
            para_by_no.get((ch, ref)) or {}).get("text", "")[:40]
        overlap = len(_shingles(sample) & hint_shingles)
        return (1 if ch == chapter_of_entry else 0, overlap)

    if len(by_chapter) == 1:
        ch = next(iter(by_chapter))
    else:
        ch = max(by_chapter, key=_score)
        if _score(ch)[1] == 0 and _score(ch)[0] == 0:
            return None
    rows = by_chapter[ch]
    if rows:
        numbered = next((r for r in rows if r.explicit), None)
        title = numbered.label.strip() if numbered is not None and numbered.label.strip() else ""
        items: list[str] = []
        for r in rows:
            piece = _cut(r.text, _EXPAND_ITEM_MAX) if r.explicit else _cut(
                f"{r.label}：{r.text}" if r.label else r.text, _EXPAND_ITEM_MAX)
            if piece and piece not in items:
                items.append(piece)
        return {"ref": ref, "title": title, "items": items[:_MAX_EXPAND_ITEMS]}
    para = para_by_no.get((ch, ref)) or {}
    items = [_cut(para.get("text") or "", _EXPAND_ITEM_MAX)]
    items += [_cut(x, _EXPAND_ITEM_MAX) for x in (para.get("items") or [])[:_MAX_EXPAND_ITEMS]]
    return {"ref": ref, "title": "", "items": [x for x in items if x][:_MAX_EXPAND_ITEMS]}


def _finalize_entry(entry: dict) -> None:
    """算标志与覆盖键：能不能从投标文件核对、报告里出现什么算"提过这条".

    标志只看命中的句子：表格一格两千字时，同一格里的其它内容不代表这条否决条款的性质；
    上级条款下的子项（开标程序里列了一串唱标内容）也一样。覆盖键则取全条。
    """
    hit = entry["flag_text"] or entry["text"] or ""
    body = " ".join(x for x in (entry["text"], *entry["items"]) if x)
    entry["procedural"] = bool(_PROC_RE.search(hit)) and not _CONTENT_RE.search(hit)
    has_requirement = bool(_REQUIRE_RE.search(hit))
    entry["conditional"] = bool(_COND_STRONG_RE.search(hit)) or (
        bool(_COND_WEAK_RE.search(hit)) and not has_requirement
    )
    keys: list[str] = []
    for k in (entry["clause_no"], *entry["refs"], *_STAGE_RE.findall(body), *_content_keys(body)):
        if k and k not in keys:
            keys.append(k)
    entry["match_keys"] = keys
    numbered = bool(entry["clause_no"])
    stage = bool(_STAGE_RE.search(body))
    # 兜底只对"有条款号"或"初步评审类别"的条款做：无编号的散句按关键词猜覆盖与否，噪音大于价值
    entry["fallback"] = (numbered or stage) and not entry["procedural"] and not entry["conditional"]
    entry.pop("flag_text", None)


def _collect_clauses(recs: list[_Rec], seen_chapter: bool, source: str) -> list[dict]:
    in_scope = [r for r in recs if not seen_chapter or not _OUT_CHAPTER_RE.search(r.chapter_title)]
    # 引用展开用的索引：表格行按所属条款号归组；正文条款 → 它自己 + 下面的子项
    rows_by_no: dict = {}
    rows_any: dict = {}
    para_by_no: dict = {}
    for r in in_scope:
        if not r.number:
            continue
        if r.kind == "table":
            rows_by_no.setdefault((r.chapter, r.number), []).append(r)
            rows_any.setdefault(r.number, []).append(r)
        elif r.explicit:
            para_by_no.setdefault((r.chapter, r.clause_no), {"text": r.text, "items": []})

    entries: list[dict] = []
    pending: Optional[dict] = None        # 正文以冒号结尾、等子项的否决条款
    ctx: Optional[dict] = None            # 最近一个带条款号的正文段落（收它的子项，引用展开时用）
    ctx_rec: Optional[_Rec] = None
    merged: dict = {}                     # (章, 上级条款号, 上级条款行号) → 由触发子项合并成的条目
    cur_chapter = None

    for r in in_scope:
        if r.chapter != cur_chapter:      # 换章：上级条款、等待子项的条款都作废
            ctx = ctx_rec = None
            pending = None
            cur_chapter = r.chapter
        if r.kind == "para" and r.explicit:
            ctx = para_by_no.get((r.chapter, r.clause_no))
            ctx_rec = r
        # 1) 等待子项的条款：后面的列表行归到它名下（子项自己带不带触发词都一样）
        if pending is not None and r.kind == "para" and r.is_item and not r.explicit:
            if _is_short_heading(r.text):
                pending = None
            elif len(pending["items"]) < _MAX_ITEMS:
                pending["items"].append(_cut(r.text, _ITEM_TEXT_MAX))
            continue
        # 2) 触发判定
        hits = _hit_sentences(r.text)
        if hits:
            selected = _select_text(r.text)
            # 正文段落不长时整段都留：要求往往写在后果句之前（「依据前附表 2.1.1、2.1.2、2.1.3 项的评审
            # 标准…有一项不符合的，作否决投标处理」）；表格一格可能两千字，只留命中的句子
            shown = r.text if r.kind == "para" and len(r.text) <= _PARA_WHOLE_MAX else selected
            # 上级条款本身不是否决条款、而它的某个子项是（「3.11 其他要求：…须包含以下内容」下的
            # 「不得参与本项目投标」）：并成一条——正文是上级条款，子项列命中的那几条
            if (r.kind == "para" and r.is_item and not r.explicit and ctx_rec is not None
                    and r.inherited_no and ctx_rec.clause_no == r.inherited_no):
                key = (r.chapter, r.inherited_no, ctx_rec.idx)
                entry = merged.get(key)
                if entry is None:
                    entry = _new_entry(ctx_rec, _cut(ctx_rec.text, _CLAUSE_TEXT_MAX), source)
                    # 触发词在子项里：条款号是上级条款的，对这条否决事项而言是沿用
                    entry["own_no"], entry["inherited"] = "", True
                    entry["line"] = r.idx + 1
                    entry["flag_text"] = ""
                    merged[key] = entry
                    entries.append(entry)
                if len(entry["items"]) < _MAX_ITEMS:
                    entry["items"].append(_cut(r.text, _ITEM_TEXT_MAX))
                entry["flag_text"] = " ".join(x for x in (entry["flag_text"], selected) if x)
                continue
            # 同一条款、同一句话在文档里重复出现：并到已有条目
            dedup = (r.chapter, r.clause_no or r.inherited_no, _WS_RE.sub("", selected or shown)[:60])
            old = next((e for e in entries if e.get("_dedup") == dedup), None)
            if old is not None:
                pending = old if _ends_with_colon(r.text) else None
                continue
            entry = _new_entry(r, shown, source)
            entry["flag_text"] = selected or shown
            entry["_dedup"] = dedup
            entries.append(entry)
            if (entry["inherited"] and not r.is_item and ctx_rec is not None
                    and ctx_rec.clause_no == r.inherited_no):
                entry["parent"] = _cut(ctx_rec.text, 160)
            if r.kind == "para" and _ends_with_colon(r.text):
                pending = entry
            else:
                entry["items"] = _inline_items(entry["text"])
                pending = None
            continue
        pending = None
        if ctx is not None and r.kind == "para" and r.is_item and not r.explicit and len(ctx["items"]) < _MAX_ITEMS:
            ctx["items"].append(_cut(r.text, _ITEM_TEXT_MAX))

    out: list[dict] = []
    for entry in entries:
        all_text = " ".join(x for x in (entry["text"], *entry["items"]) if x)
        entry["refs"] = [n for n in _ref_numbers(all_text) if n != entry["clause_no"]]
        for ref in entry["refs"]:
            exp = _expand_ref(ref, entry, rows_by_no, rows_any, para_by_no)
            if exp is not None:
                entry["expanded"].append(exp)
        _finalize_entry(entry)
        entry.pop("_dedup", None)
        out.append(entry)
    return out[:_MAX_CLAUSES]


def scan_rejection_clauses(text: str, *, source: str = "") -> list[dict]:
    """招标文件解析结果 → 否决条款条目（按出现顺序，最多 _MAX_CLAUSES 条）.

    每条的 meta：clause_no / own_no / inherited（条款号是沿用的上级条款）/ parent（被沿用的条款原文）/
    label / text / items（条款下的子项）/ refs（条款引用的其它条款号）/ expanded（被引用条款在前附表里的
    条目）/ procedural（递交 / 开标环节的程序性要求）/ conditional（结果取决于评审过程中的行为）/
    fallback（报告没提及时要不要兜底）/ match_keys（报告里出现哪些键算"提过这条"）。
    """
    recs, seen_chapter = _parse_lines((text or "")[:_SCAN_CHAR_LIMIT].splitlines())
    return _collect_clauses(recs, seen_chapter, source=source)


# ---------------------------------------------------------------------------
# 预检条目 → 提示词 / 兜底明细
# ---------------------------------------------------------------------------

_CLAUSE_FIX = "请对照招标文件原文逐条核对该条款，确认投标文件已满足；不满足的按条款要求补充或修改。"


def rule_code_of(rule_doc: Any) -> str:
    """规则文档名 / 路径 → 大类编码（'docs/rules/A009 明确否决条款检查.md' → 'A009'）."""
    name = str(rule_doc or "").replace("\\", "/").rsplit("/", 1)[-1]
    m = re.match(r"([A-Z]{1,3}\d{2,4})", name)
    return m.group(1) if m else name.split(" ", 1)[0].replace(".md", "")


def to_precheck(entry: dict, target_rules: tuple = ("A009",)) -> dict:
    """否决条款条目 → 预检条目（各扫描器共用的形状；target_rules 默认投给 A009）."""
    no = entry.get("clause_no") or ""
    chapter = entry.get("chapter") or ""
    where = " · ".join(x for x in (chapter, entry.get("section") or "") if x)
    label = entry.get("label") or ""
    if no:
        location = f"{where} · 第 {no} 条" if where else f"招标文件 · 第 {no} 条"
        title = f"招标文件第 {no} 条可能导致否决投标"
    else:
        location = where or "招标文件"
        title = "招标文件有一处可能导致否决投标的表述"
    detail = "，".join(x for x in (
        label,
        "沿用上级条款号" if entry.get("inherited") else "",
        "递交 / 开标环节的程序性要求" if entry.get("procedural") else "",
        "结果取决于评审过程中的行为" if entry.get("conditional") else "",
    ) if x)
    return {
        "code": entry["code"],
        "target_rules": list(target_rules),
        "severity": "major",
        "title": title,
        "detail": detail,
        "location": location,
        "basis": " ".join(x for x in (entry.get("text") or "", *(entry.get("items") or [])) if x),
        "fix": _CLAUSE_FIX,
        "match_keys": list(entry.get("match_keys") or []),
        "fallback": bool(entry.get("fallback")),
        "meta": entry,
    }


def prechecks_for_rule(prechecks: Iterable[dict] | None, rule_doc: Any) -> list[dict]:
    """预检条目里投给这个规则大类的部分."""
    code = rule_code_of(rule_doc)
    return [p for p in (prechecks or []) if code in (p.get("target_rules") or [])]


_NUM_IN_TEXT_RE_CACHE: dict = {}


def _number_mentioned(number: str, report_norm: str) -> bool:
    """报告里提到这个条款号（3.1.2 不因 13.1.2 / 3.1.21 / 3.1.2.1 而算提到；A3.4 也不因 A3.4.1 而算）."""
    rx = _NUM_IN_TEXT_RE_CACHE.get(number)
    if rx is None:
        rx = re.compile(r"(?<![\d.A-Z])" + re.escape(number) + r"(?!\.?\d)")
        _NUM_IN_TEXT_RE_CACHE[number] = rx
    return rx.search(report_norm) is not None


def _norm_report(report_text: str) -> str:
    """报告文本归一：去掉 markdown 强调标记，以及条款号内部被拆开的空白（「3. 1. 2」）."""
    s = str(report_text or "")
    s = re.sub(r"[\*`_~]+", "", s)
    s = re.sub(r"(?<=\d)[ \t\u3000]+(?=[.．])|(?<=[.．])[ \t\u3000]+(?=\d)", "", s)
    return s


def clause_covered(entry_or_precheck: dict, report_text: str) -> bool:
    """子代理报告有没有"提过"这条否决条款.

    提到条款号（或它引用的条款号）算覆盖；有条款号但没被提到的，要有两个内容词组同时出现才算；
    初步评审类别（形式 / 资格 / 响应性）按类别词算；没有条款号的散句按内容词组算。
    """
    meta = entry_or_precheck.get("meta") if "meta" in entry_or_precheck else entry_or_precheck
    meta = meta if isinstance(meta, dict) else entry_or_precheck
    keys = meta.get("match_keys") or entry_or_precheck.get("match_keys") or []
    report = _norm_report(report_text)
    numbers = [k for k in keys if _CELL_CLAUSE_RE.match(k)]
    if any(_number_mentioned(n, report) for n in numbers):
        return True
    words = [k for k in keys if not _CELL_CLAUSE_RE.match(k)]
    if not numbers:
        return any(w in report for w in words)
    hits = sum(1 for w in words if w in report)
    if any(_STAGE_RE.fullmatch(w) for w in words) and hits:
        return True
    return hits >= 2


def uncovered_prechecks(prechecks: Iterable[dict] | None, report_text: str) -> list[dict]:
    """需要兜底、而报告没有覆盖的预检条目."""
    return [p for p in (prechecks or []) if p.get("fallback") and not clause_covered(p, report_text)]


def fallback_findings(
    prechecks: Iterable[dict] | None,
    report_text: str,
    *,
    rule_doc_name: str,
    max_items: int = _MAX_FALLBACKS_PER_RULE,
) -> list[dict]:
    """预检条目 → 兜底的 ReviewResult 明细（检查项名 = PRECHECK_CHECK_ITEM，由汇总层按提示性行承接）.

    这些行是"AI 没核对到的线索"，不是查出来的问题：等级取条目的 severity（汇总层封顶到 major）、
    一律待确认。同一份招标文件分几处解析、或多份招标文件重复同一条款时按（条款号, 正文）去重；
    最多 max_items 条，超出部分在最后一条里说明还有几条。
    """
    from backend.services.review_consolidation.common import PRECHECK_CHECK_ITEM

    unique: list[dict] = []
    seen: set = set()
    for p in uncovered_prechecks(prechecks, report_text):
        meta = p.get("meta") or {}
        key = (meta.get("clause_no") or "", (p.get("basis") or "")[:40])
        if key not in seen:
            seen.add(key)
            unique.append(p)
    missed = unique
    if not missed:
        return []
    rule_code = rule_code_of(rule_doc_name)
    out: list[dict] = []
    for i, p in enumerate(missed[:max_items], start=1):
        meta = p.get("meta") or {}
        no = meta.get("clause_no") or ""
        where = meta.get("chapter") or ""
        basis = (p.get("basis") or "")[:170]
        if no:
            explanation = (
                f"{where}第 {no} 条规定「{basis}」，AI 审查报告未提及该条款，投标文件是否满足未经核对。"
                f"请人工对照原文逐条核对。"
            )
        else:
            explanation = (
                f"{where}规定「{basis}」，AI 审查报告未提及该表述，投标文件是否满足未经核对。请人工核对。"
            )
        out.append({
            "rule_doc_name": rule_doc_name,
            "check_item_name": PRECHECK_CHECK_ITEM,
            "requirement_key": f"precheck_{p.get('code')}_{rule_code}_{i:03d}",
            "requirement_content": (p.get("basis") or "")[:2000],
            "bid_content": None,
            "is_compliant": False,
            "severity": p.get("severity") if p.get("severity") in ("critical", "major", "minor") else "major",
            "explanation": explanation,
            "suggestion": p.get("fix") or _CLAUSE_FIX,
        })
    rest = len(missed) - max_items
    if rest > 0 and out:
        out[-1]["explanation"] += f"另有 {rest} 处同类条款报告也未提及（已省略）。"
    return out


# ---------------------------------------------------------------------------
# 提示词
# ---------------------------------------------------------------------------

_COVERAGE_RULE = (
    "核对要求：\n"
    "- 上面每一条都要在报告里给出结论，写法固定为「条款 3.1.1：已核对，满足 / 不满足（见检查项N）/ "
    "无法确认（原因）」；「已满足」的条款也要逐条写，不要合并、不要省略——程序会按条款号核对报告有没有"
    "覆盖，没写到的条款会作为「未经 AI 确认」的提示单独列给用户。\n"
    "- 程序只认得出带「否决 / 废标 / 无效 / 拒收 / 不通过评审」等字样的条款，「有一项不合格即…」"
    "这类间接表述要靠你通读识别，发现后在检查项1里补充。\n"
    "- 程序只做定位、不下结论：条款是否适用于本次投标、投标文件是否满足，以你对原文的核对为准。"
)


def _where_of(entry: dict) -> str:
    return " · ".join(x for x in (entry.get("chapter") or "", entry.get("section") or "") if x)


def _render_rejection(prechecks: list[dict]) -> str:
    entries = [p.get("meta") or {} for p in prechecks]
    lines = [
        "【代码预检提示（程序扫描出的定位线索，未经 AI 核实——请逐条核实，不要照抄结论）】",
        f"一、可能导致否决 / 废标 / 无效的条款：程序在招标文件里扫到 {len(entries)} 处（以原文为准，"
        f"间接表述可能有遗漏或多算）。",
    ]
    n = 0
    for e in entries:
        if e.get("procedural"):
            continue
        n += 1
        no = e.get("clause_no") or ""
        where = _where_of(e)
        inherited = "（沿用上级条款号）" if e.get("inherited") else ""
        head = f"{n}. 【{where} · 第 {no} 条{inherited}】" if no else f"{n}. 【{where or '招标文件正文'}】"
        note = "（结果取决于评审过程中的行为，说明即可）" if e.get("conditional") else ""
        label = e.get("label") or ""
        lines.append(f"{head}{label + '：' if label else ''}{e.get('text', '')}{note}")
        for it in (e.get("items") or [])[:_MAX_ITEMS]:
            lines.append(f"   - 子项：{it}")
        expanded_refs = set()
        for exp in (e.get("expanded") or [])[:_MAX_EXPAND_GROUPS]:
            expanded_refs.add(exp["ref"])
            title = f"（{exp['title']}）" if exp.get("title") else ""
            items = (exp.get("items") or [])[:_MAX_EXPAND_ITEMS]
            if len(items) <= 1:
                lines.append(f"   - 引用 {exp['ref']}{title}：{items[0] if items else ''}")
            else:
                lines.append(f"   - 引用 {exp['ref']}{title}：")
                lines.extend(f"       · {item}" for item in items)
        for ref in [x for x in (e.get("refs") or []) if x not in expanded_refs][:6]:
            lines.append(f"   - 引用条款 {ref}（请一并核对）")
    procedural = [e for e in entries if e.get("procedural")]
    if procedural:
        nos: list = []
        for e in procedural:
            if e.get("clause_no") and e["clause_no"] not in nos:
                nos.append(e["clause_no"])
        where_nos = f"条款 {'、'.join(nos)}" if nos else "多数无编号"
        lines.append(
            f"另有 {len(procedural)} 处属于递交 / 解密 / 开标环节的程序性要求（{where_nos}），"
            f"无法从投标文件核对，在检查项1的清单里列出条款号并注明「递交环节要求，不适用」即可。"
        )
    lines.append(_COVERAGE_RULE.rstrip("\n"))
    return "\n".join(lines) + "\n\n"


def render_precheck_section(prechecks: Iterable[dict] | None) -> str:
    """预检条目 → 写进子代理任务提示词的一段文字；没有条目返回空串.

    否决条款（rejection_clause）有专门的清单式写法；其余类别按「标题 / 位置 / 说明」逐条列出。
    任何渲染异常都由调用方兜住（只是少一段提示）。
    """
    items = list(prechecks or [])
    if not items:
        return ""
    out: list[str] = []
    ordinal = "一二三四五六七八九"
    rejection = [p for p in items if p.get("code") == PRECHECK_REJECTION]
    if rejection:
        out.append(_render_rejection(rejection))
    others = [p for p in items if p.get("code") != PRECHECK_REJECTION]
    if others:
        mark = ordinal[1 if rejection else 0]
        out.append(f"{mark}、其它定位线索（程序扫描，共 {len(others)} 条，请逐条核实）：")
        for i, p in enumerate(others, start=1):
            loc = f"（{p.get('location')}）" if p.get("location") else ""
            basis = f" 依据：{_cut(p.get('basis'), 160)}" if p.get("basis") else ""
            out.append(f"{i}. {p.get('title')}{loc}：{p.get('detail')}{basis}")
        out.append("这些线索未经核实：属实的写进对应检查项的不符合项，不属实的不必写。\n")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# 入口：读文件、按勾选的规则筛选
# ---------------------------------------------------------------------------

def build_prechecks(
    tender_docs: Iterable[tuple[str, str]] | None,
    bid_docs: Iterable[tuple[str, str]] | None = None,
    selected_rules: Iterable[str] | None = None,
) -> list[dict]:
    """读招标 / 投标文件的解析结果，跑全部扫描器，返回预检条目.

    tender_docs / bid_docs：[(文件名, 解析后的 markdown 路径)]。selected_rules：用户勾选的规则文档名；
    None = 不过滤。单个文件读不了只是少它的线索，不抛异常。
    """
    out: list[dict] = []
    for name, path in (tender_docs or []):
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001 — 读不了就不扫这个文件
            logger.warning("[Precheck] cannot read tender doc %s: %s", name, e)
            continue
        out.extend(to_precheck(e) for e in scan_rejection_clauses(text, source=name))
    if selected_rules is not None:
        allowed = {rule_code_of(r) for r in selected_rules}
        out = [p for p in out if set(p.get("target_rules") or []) & allowed]
    return out
