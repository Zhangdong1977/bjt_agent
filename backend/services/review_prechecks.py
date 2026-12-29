"""代码预检：审查开始前，程序对招标 / 投标文件解析结果做的确定性扫描（纯函数，零 LLM）.

2026-12-05 用户反馈：招标文件里有 9 处否决条款，A009 子代理只核对了 4 处；4.3.6 的「分包书面说明」
要求，子代理换了 14 种关键词都没搜到；投标函报价栏空着、履约保证金只写了数没写单位、财务表加不平，
报告里都没提。靠模型自己想关键词、自己发现异常，覆盖面没有保证——程序先把"位置"找出来交给它逐条核实：

- 否决条款穷举（scan_rejection_clauses → A009）：招标文件里所有"否决 / 废标 / 无效 / 拒收 / 不通过
  评审 / 不得参加投标"类条款——前附表的表格行、正文条款、条款下的子项，以及条款引用的前附表条目
  （「有一项不符合前附表 2.1.1、2.1.2、2.1.3 评审标准的，作否决投标处理」→ 把这三条下的全部评审因素
  带出来）；
- 关键数值机检（文件后半部分）：财务状况表逐年勾稽 / 缺年度 / 缺单位（→ B001）、投标函附录里缺单位的
  数值（→ A004）、同一事项多处取值不一致（→ A003、A004）、招标文件要求提供的声明在投标文件里检索不到
  （→ A009、A012）、项目名称 / 编号对不上（→ A011）、模板残留（→ A001、A013）、近似重复的段落（→ A013）。

产出统一的"预检条目"：写进目标规则子代理的任务提示词（render_precheck_section）；子代理跑完后用
它的报告做覆盖核对——报告里没提到的兜底成一条「预检提示（未经 AI 确认）」明细（fallback_findings），
在清单里照常列出、待确认、不计涉废标。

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


def _plain(line: str) -> str:
    """只去标题井号、引用符和加粗标记——保留下划线（「____年____月」是要查的空白线，_clean 会把它当强调标记删掉）."""
    s = re.sub(r"^(?:#{1,6}|>)\s*", "", line.strip())
    return s.replace("**", "").strip()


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


def precheck_covered(precheck: dict, report_text: str) -> bool:
    """子代理报告有没有"提过"这条预检线索.

    否决条款按条款号 / 内容词组（见 clause_covered）；其余线索按 cover_groups——每一组里至少有一个词
    出现在报告里才算提到（年份 + 财务 + "大于 / 不一致"）。没有可核对的键的线索不猜，按已覆盖算。
    """
    if precheck.get("code") == PRECHECK_REJECTION or not precheck.get("cover_groups"):
        return clause_covered(precheck, report_text)
    report = _norm_report(report_text)
    return all(any(k in report for k in group) for group in precheck["cover_groups"])


def uncovered_prechecks(prechecks: Iterable[dict] | None, report_text: str) -> list[dict]:
    """需要兜底、而报告没有覆盖的预检条目."""
    return [p for p in (prechecks or []) if p.get("fallback") and not precheck_covered(p, report_text)]


def fallback_findings(
    prechecks: Iterable[dict] | None,
    report_text: str,
    *,
    rule_doc_name: str,
    max_items: int = _MAX_FALLBACKS_PER_RULE,
) -> list[dict]:
    """预检条目 → 兜底的 ReviewResult 明细（检查项名 = PRECHECK_CHECK_ITEM，由汇总层按提示性行承接）.

    这些行是"AI 没核对到的线索"，不是查出来的问题：等级取条目的 severity（汇总层封顶到 major）、
    一律待确认。同一条否决条款在几处解析、或多份招标文件里重复出现时去重——按（种类, 条款号, 标题, 正文）：
    财务表各年度的勾稽、同一张表缺单位的线索正文相同，但说的是不同的事，不能合并；
    最多 max_items 条，超出部分在最后一条里说明还有几条。
    """
    from backend.services.review_consolidation.common import PRECHECK_CHECK_ITEM

    unique: list[dict] = []
    seen: set = set()
    for p in uncovered_prechecks(prechecks, report_text):
        meta = p.get("meta") or {}
        key = (p.get("code"), meta.get("clause_no") or "", p.get("title") or "", (p.get("basis") or "")[:40])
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
        if p.get("code") != PRECHECK_REJECTION:
            explanation = (
                f"{p.get('title')}：{p.get('detail')} AI 审查报告未提及这一处，请人工对照原件确认。"
            )
        elif no:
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
# 关键数值机检（P2-8）：财务表勾稽、缺单位的数值、同一数值多处不一致、必备材料是否检索得到、
# 项目名称 / 编号、模板残留、近似重复段落。都是定位线索，不下结论。
# ---------------------------------------------------------------------------

PRECHECK_FINANCE = "finance_table"
PRECHECK_UNIT = "unit_missing"
PRECHECK_NUMERIC = "numeric_consistency"
PRECHECK_DOCUMENT = "required_document"
PRECHECK_NAME_NUMBER = "name_number"
PRECHECK_RESIDUE = "template_residue"
PRECHECK_DUPLICATE = "duplicate_paragraph"

_MAX_PER_SCANNER = 8
_IMG_MD_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_FISCAL_WORDS = ("财务", "资产", "净资产", "负债", "营业收入", "净利润", "审计")
_ISSUE_WORDS = ("不一致", "不符", "对不上", "大于", "超过", "小于", "低于", "不相等", "勾稽", "相等", "平衡",
                "有误", "错误", "差额", "相差", "缺失", "缺", "未注明", "空白", "未填写")
_MISSING_WORDS = ("缺", "未提供", "没有", "漏", "未附", "未填写", "完整", "齐全", "均有", "包含", "满足", "一致")


def _precheck(
    code: str,
    rules: tuple,
    title: str,
    detail: str,
    location: str,
    basis: str,
    fix: str,
    cover_groups: list,
    *,
    severity: str = "major",
    meta: Optional[dict] = None,
) -> dict:
    """各扫描器共用的预检条目。cover_groups：报告里每一组至少出现一个词才算"提过这条"."""
    groups = [list(dict.fromkeys(k for k in g if k)) for g in cover_groups]
    return {
        "code": code,
        "target_rules": list(rules),
        "severity": severity,
        "title": title,
        "detail": detail,
        "location": location,
        "basis": _cut(basis, 400),
        "fix": fix,
        "match_keys": [k for g in groups for k in g],
        "cover_groups": groups,
        "fallback": bool(groups),
        "meta": meta or {},
    }


def _iter_tables(lines: list[str]) -> list[list[tuple[int, list[str]]]]:
    """markdown 表格 → [(行号, 单元格)…] 的列表；分隔线行不计."""
    tables: list = []
    cur: list = []
    for i, raw in enumerate(lines):
        if raw.strip().startswith("|"):
            cells = _table_cells(_clean(raw))
            if all(not c or _SEPARATOR_CELL_RE.match(c) for c in cells):
                continue                      # 分隔线：不算一行，也不打断表格
            if any(cells):
                cur.append((i + 1, cells))
                continue
        if cur:
            tables.append(cur)
            cur = []
    if cur:
        tables.append(cur)
    return tables


def _num(value: Any) -> Optional[float]:
    """单元格 / 文本里的数：千分位、全角数字、括号负数."""
    s = str(value or "").strip()
    if not s:
        return None
    neg = False
    if re.fullmatch(r"[（(][^（）()]*[)）]", s):
        neg, s = True, s[1:-1]
    s = s.translate(str.maketrans("０１２３４５６７８９．，－", "0123456789.,-")).replace(",", "").replace(" ", "")
    if not re.fullmatch(r"[-+]?\d+(?:\.\d+)?", s):
        return None
    v = float(s)
    return -v if neg else v


def _fmt(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".") if abs(v - round(v)) > 1e-9 else str(int(round(v)))


def _past_project_lines(lines: list[str]) -> set[int]:
    """业绩 / 类似项目表的行号：表里有「发包人 / 合同价格 / 开竣工日期」这类行的，里面的项目名称、工期
    都是别的项目的，不能拿来跟招标文件比."""
    out: set[int] = set()
    for table in _iter_tables(lines):
        if any(_PAST_PROJECT_WORDS.search(c) for _ln, cells in table for c in cells):
            out.update(ln for ln, _c in table)
    return out


# ---- 财务表勾稽 ---------------------------------------------------------------

_FIN_KIND_RE = re.compile(
    r"(?P<assets>资产总计|资产总额|资产合计|总资产(?!率|报酬|周转|贡献|回报))"
    r"|(?P<equity>所有者权益(?:合计|总额)?|股东权益(?:合计|总额)?|净资产)"
    r"|(?P<liab>负债合计|负债总额|负债总计|总负债)"
    r"|(?P<current>流动资产(?:合计|总额)?)"
    r"|(?P<fixed>固定资产(?:净值|净额|合计)?)"
)
_FIN_UNIT_WORDS = ("万元", "亿元", "千元", "元", "人民币元", "人民币万元")
# 表上方几行里要有这些字才算财务状况表（业绩表也有年份列）
_FISCAL_WORD_RE = re.compile(r"财务|资产负债|经营状况|经营情况|资产状况|损益")
# 勾稽允许的相对误差：数据保留两位小数、单位到万元时四舍五入的误差远小于这个数
_FIN_TOL = 0.005


_YEAR_RANGE_RE = re.compile(r"((?:19|20)\d{2})\s*(?:年|度)?\s*[—\-–～~至到]{1,2}\s*((?:19|20)\d{2})")


def _finance_years(tender_text: str) -> list[int]:
    """招标文件要求的财务年度：「财务状况 2023年—2025年」「2021-2023 年度审计报告」——年份区间要与"财务"
    在同一行，取"财务"之后的第一个（没有就取这一行的第一个），跨度不超过 6 年."""
    for raw in (tender_text or "").splitlines():
        at = raw.find("财务")
        if at < 0:
            continue
        ranges = [
            (int(m.group(1)), int(m.group(2)), m.start())
            for m in _YEAR_RANGE_RE.finditer(raw)
            if 1990 <= int(m.group(1)) <= int(m.group(2)) <= int(m.group(1)) + 6
        ]
        if not ranges:
            continue
        after = [r for r in ranges if r[2] >= at]
        a, b, _ = after[0] if after else ranges[0]
        return list(range(a, b + 1))
    return []


def _cell_year(cell: str) -> Optional[int]:
    m = re.match(r"^[\s\(（\[【]*((?:19|20)\d{2})\s*(?:年|度|$)", str(cell or ""))
    return int(m.group(1)) if m else None


def _fin_label(cell: str) -> str:
    """行首格 → 指标名：去掉「二、」「3.」这类序号."""
    return re.sub(r"^[一二三四五六七八九十百\d]+[、.．)）]\s*", "", str(cell or "").strip())


def _fin_value(cell: str) -> tuple[Optional[float], bool]:
    """数据格 → (数值, 格内是否自带单位)."""
    s = str(cell or "").strip()
    m = re.search(r"(亿元|万元|千元|人民币元|人民币万元|元)\s*$", s)
    if m:
        s = s[:m.start()].strip()
    return _num(s), bool(m)


def _scan_finance_table(table: list, above: list[str], required: list[int]) -> list[dict]:
    """一张财务表 → 勾稽 / 缺年度 / 缺单位的线索；不是财务表返回空."""
    rows = table
    header_i, col_years = None, {}
    for i, (_ln, cells) in enumerate(rows):
        years = {j: y for j, c in enumerate(cells) if (y := _cell_year(c)) is not None}
        if len(years) >= 2:
            header_i, col_years = i, years
            break
    transposed = False
    if header_i is None:
        # 转置表：第一列是年份
        if sum(1 for _ln, cells in rows if cells and _cell_year(cells[0]) is not None) >= 2:
            transposed = True
        else:
            return []

    data: dict[int, dict[str, float]] = {}
    row_text: dict[str, str] = {}                  # 指标 → 原始行（写进依据）
    unit_found = False

    def take(year: int, kind: str, value: Optional[float], has_unit: bool, ln: int, cells: list) -> None:
        nonlocal unit_found
        unit_found = unit_found or has_unit
        if value is not None:
            data.setdefault(year, {}).setdefault(kind, value)
            row_text.setdefault(kind, f"第 {ln} 行：" + " | ".join(c for c in cells if c))

    if not transposed:
        header = rows[header_i][1]
        unit_col = next((j for j, c in enumerate(header) if c == "单位"), None)
        for ln, cells in rows[header_i + 1:]:
            label = _fin_label(cells[0])
            m = _FIN_KIND_RE.search(label)
            if not label or not m or re.search(r"负债[和及与]所有者权益", label):
                continue
            if unit_col is not None and unit_col < len(cells) and cells[unit_col] in _FIN_UNIT_WORDS:
                unit_found = True
            for j, year in col_years.items():
                if j >= len(cells):
                    continue
                value, has_unit = _fin_value(cells[j])
                take(year, m.lastgroup, value, has_unit, ln, cells)
    else:
        head_cells = rows[0][1]
        kinds = {j: _FIN_KIND_RE.search(_fin_label(c)) for j, c in enumerate(head_cells) if j > 0}
        for ln, cells in rows:
            year = _cell_year(cells[0]) if cells else None
            if year is None:
                continue
            for j, m in kinds.items():
                if m is not None and j < len(cells):
                    value, has_unit = _fin_value(cells[j])
                    take(year, m.lastgroup, value, has_unit, ln, cells)
    if len({k for d in data.values() for k in d}) < 2:
        return []

    caption = next((_fin_label(a) for a in reversed(above) if _FISCAL_WORD_RE.search(a)), "")
    caption = _cut(caption, 30) or "财务状况表"
    loc = f"投标文件 · {caption}（第 {rows[0][0]} 行起）"
    years = sorted(data)

    def basis_of(*kinds: str) -> str:
        return "\n".join(row_text[k] for k in kinds if k in row_text)

    out: list[dict] = []
    if required:
        missing = [y for y in required if y not in years]
        if missing:
            shown = "、".join(str(y) for y in missing)
            out.append(_precheck(
                PRECHECK_FINANCE, ("B001",), f"财务状况表缺 {shown} 年度",
                f"招标文件要求 {required[0]}—{required[-1]} 年的财务状况，表里只有 {'、'.join(map(str, years))} 年"
                f"（公司成立于所缺年份之后的，按招标文件说明即可）。",
                loc, basis_of(*row_text), "按招标文件要求的年度补齐财务数据，或说明成立时间。",
                [[str(y) for y in missing], list(_FISCAL_WORDS), list(_MISSING_WORDS)],
                meta={"years": missing, "table_line": rows[0][0]},
            ))
    for year in years:
        d = data[year]
        if all(k in d for k in ("assets", "liab", "equity")):
            total = d["liab"] + d["equity"]
            diff = d["assets"] - total
            if abs(diff) > _FIN_TOL * max(abs(d["assets"]), 1.0):
                out.append(_precheck(
                    PRECHECK_FINANCE, ("B001",), f"财务状况表 {year} 年度资产不等于负债加净资产",
                    f"资产 {_fmt(d['assets'])}，负债 {_fmt(d['liab'])} + 净资产 {_fmt(d['equity'])} = "
                    f"{_fmt(total)}，相差 {_fmt(diff)}（{abs(diff) / max(abs(d['assets']), 1.0) * 100:.1f}%）。",
                    loc, basis_of("assets", "liab", "equity"), "对照审计报告原件核实；录入有误的更正，口径不同的在表下注明。",
                    [[str(year)], list(_FISCAL_WORDS), list(_ISSUE_WORDS)],
                    meta={"year": year, "kind": "balance", "diff": diff},
                ))
        if all(k in d for k in ("assets", "current", "fixed")) and min(d["assets"], d["current"], d["fixed"]) >= 0:
            total = d["current"] + d["fixed"]
            if total > d["assets"] * (1 + _FIN_TOL):
                out.append(_precheck(
                    PRECHECK_FINANCE, ("B001",), f"财务状况表 {year} 年度流动资产加固定资产大于总资产",
                    f"流动资产 {_fmt(d['current'])} + 固定资产 {_fmt(d['fixed'])} = {_fmt(total)}，大于资产总计 "
                    f"{_fmt(d['assets'])}（超出 {100 * (total / d['assets'] - 1):.1f}%）。",
                    loc, basis_of("assets", "current", "fixed"), "对照审计报告原件核实三处数据；录入有误的更正。",
                    [[str(year)], ("流动资产", "固定资产", "总资产", "资产总计"), list(_ISSUE_WORDS)],
                    meta={"year": year, "kind": "composition", "diff": total - d["assets"]},
                ))
        if d.get("equity") is not None and d["equity"] < 0:
            out.append(_precheck(
                PRECHECK_FINANCE, ("B001",), f"财务状况表 {year} 年度净资产为负",
                f"{year} 年度净资产 / 所有者权益为 {_fmt(d['equity'])}，可能资不抵债。",
                loc, basis_of("equity"), "核对审计报告；招标文件对净资产有要求的，判断是否满足。",
                [[str(year)], ("净资产", "所有者权益"), ("为负", "负", "资不抵债", "小于", "低于")],
                meta={"year": year, "kind": "negative_equity"},
            ))
    if not unit_found:
        out.append(_precheck(
            PRECHECK_FINANCE, ("B001",), "财务状况表未注明金额单位",
            "表里没有单位栏，数据后面也没写「万元 / 元」，无法判断数据是元还是万元。",
            loc, basis_of(*row_text), "在表头或表下注明金额单位。",
            [("单位", "元", "万元"), list(_FISCAL_WORDS), ("未注明", "缺失", "空白", "无法", "不清", "未填写")],
            meta={"kind": "unit"},
        ))
    return out


def scan_finance_tables(bid_text: str, tender_text: str = "") -> list[dict]:
    """投标文件里的财务状况表：逐年勾稽、要求年度齐不齐、单位注明没有（→ B001）."""
    lines = (bid_text or "").splitlines()
    required = _finance_years(tender_text or "")
    out: list[dict] = []
    for table in _iter_tables(lines):
        first = table[0][0] - 1
        # 表上方最近几个非空行（表格常以一个空行开头）
        above = [_clean(x) for x in lines[max(0, first - 8):first] if x.strip()][-4:]
        if not any(_FISCAL_WORD_RE.search(a) for a in above):
            continue
        try:
            out.extend(_scan_finance_table(table, above, required))
        except Exception as e:  # noqa: BLE001 — 单张表出错不影响其它表
            logger.warning("[Precheck] finance table scan failed at line %s: %s", table[0][0], e)
        if len(out) >= _MAX_PER_SCANNER:
            break
    return out[:_MAX_PER_SCANNER]


# ---- 投标函附录里缺单位的数值 ---------------------------------------------------

_QTY_RE = re.compile(
    r"(?<![\d.])(\d{1,9}(?:\.\d{1,4})?)\s*(%|％|日历天|工作日|万元|亿元|千元|元|个月|年|月|天|日|倍)"
)
_BARE_NUM_RE = re.compile(
    r"(?<![\d.．,，:：A-Za-z×xX*/\-])(\d{1,7}(?:\.\d{1,4})?)"
    r"(?!\s?[\d.．,，:：A-Za-z×xX*/%％元万亿千百角分天日周年月号个页次条份人米吨克秒‰])"
)
def _qty_family(unit: str) -> tuple[str, float, str]:
    """单位 → (量纲, 换算系数, 同单位比较用的规范单位)."""
    if unit in ("%", "％"):
        return "percent", 1.0, "%"
    if unit == "倍":
        return "percent", 100.0, "%"
    if unit == "元":
        return "money", 1.0, "元"
    if unit == "千元":
        return "money", 1e3, "元"
    if unit == "万元":
        return "money", 1e4, "元"
    if unit == "亿元":
        return "money", 1e8, "元"
    if unit in ("日历天", "工作日", "天", "日"):
        return "time", 1.0, "天"
    if unit in ("个月", "月"):
        return "time", 30.0, "月"
    return "time", 365.0, "年"


def _qtys(text: str) -> list[tuple[float, str, str]]:
    """一段文字里的「数值 + 单位」：[(数值, 单位, 量纲)]。日期里的年月日（2026年12月01日）不算量."""
    out: list[tuple[float, str, str]] = []
    for m in _QTY_RE.finditer(text or ""):
        try:
            v = float(m.group(1))
        except ValueError:
            continue
        unit = m.group(2)
        if (unit == "年" and 1900 <= v <= 2100) or (unit in ("月", "日") and v <= 31):
            continue
        out.append((v, unit, _qty_family(unit)[0]))
    return out


# 换算后相差超过这个比例才算两个不同的取值
_NUMERIC_TOL = 0.05


def _same_qty(a: tuple, b: tuple) -> bool:
    """两个取值是不是同一个值：同单位（天 / 月 / 年 / 元 / %）必须相等；不同单位换算后比，留 5% 给月的换算."""
    if a[3] == b[3]:
        return abs(a[0] - b[0]) <= 1e-9
    return abs(a[0] - b[0]) <= _NUMERIC_TOL * max(abs(a[0]), abs(b[0]), 1.0)


def scan_appendix_units(bid_text: str, tender_text: str = "") -> list[dict]:
    """投标函附录（条款名称 | 约定内容）里：招标文件写了带单位的量，投标文件只写了个数（→ A004）.

    宣威标书：「履约担保金额：缴纳中标总金额 8 的履约保证金」，招标文件是「合同总价的8%」。
    只在招标文件里能找到同一事项的带单位数值、且两边的数相等（或明显不等）时才报，不凭空猜。
    """
    lines = (bid_text or "").splitlines()
    tender_lines = (tender_text or "").splitlines()
    out: list[dict] = []
    seen: set = set()
    for table in _iter_tables(lines):
        head_i = next((i for i, (_ln, cells) in enumerate(table) if any("条款名称" in c for c in cells)), None)
        if head_i is None:
            continue
        for ln, cells in table[head_i + 1:]:
            if len(cells) < 3 or not re.fullmatch(r"\d{1,2}", (cells[0] or "").strip()):
                continue
            name, content = cells[1].strip(), cells[2].strip()
            core = re.sub(r"(?:金额|比例|期限|时间|名称|要求|费率|限额|利率|的|数)$", "", name) or name
            if len(core) < 2 or (core, content) in seen:
                continue
            tender_qty, tender_snip = None, ""
            for tl in tender_lines:
                clean = _clean(tl)
                if core not in clean:
                    continue
                # 招标文件里紧挨着这个事项的「数值 + 单位」
                for qm in _QTY_RE.finditer(clean):
                    qty = _qtys(qm.group(0))
                    if qty and core in clean[max(0, qm.start() - 40):qm.start()]:
                        tender_qty = qty[0]
                        start = max(clean.rfind(core, 0, qm.start()), qm.start() - 30, 0)
                        tender_snip = _cut(clean[start:qm.end()].strip("| "), 80)
                        break
                if tender_qty:
                    break
            if tender_qty is None:
                continue
            bare = [m for m in _BARE_NUM_RE.finditer(_IMG_MD_RE.sub("", content))]
            own = _qtys(content)
            if own:
                continue                     # 自己带了单位：数值对不对交给 A004 的子代理
            if not bare:
                continue
            seen.add((core, content))
            value = float(bare[0].group(1))
            same = abs(value - tender_qty[0]) < 1e-6
            out.append(_precheck(
                PRECHECK_UNIT, ("A004",),
                f"投标函附录「{name}」只写了数 {bare[0].group(1)}，没有单位",
                f"投标文件写作「{_cut(content, 60)}」；招标文件为「{tender_snip}」（{tender_qty[0]:g}{tender_qty[1]}）。"
                + ("数值相同、疑似漏写单位" if same else "数值也与招标文件不同"),
                f"投标文件 · 投标函附录第 {ln} 行（{name}）", content,
                "按招标文件补写单位" + ("。" if same else "并核对取值。"),
                [[core], ("单位", "%", "％", "百分", "比例", "不一致", "不符", "漏", "缺失")],
                meta={"value": value, "tender": list(tender_qty[:2])},
            ))
            if len(out) >= _MAX_PER_SCANNER:
                return out
    return out


# ---- 同一数值在投标文件里多处不一致 ---------------------------------------------

_NUMERIC_FIELDS = (
    ("工期", re.compile(r"(?:施工工期|计划工期|合同工期|工期)(?!偏差|违约)"), "time"),
    ("投标有效期", re.compile(r"投标有效期|投标文件有效期"), "time"),
    ("质保期", re.compile(r"质保期|保修期|质量保证期|质量保修期"), "time"),
    ("履约担保比例", re.compile(r"履约保证金|履约担保|履约保函"), "percent"),
    ("投标保证金金额", re.compile(r"投标保证金|投标担保"), "money"),
)


def scan_numeric_consistency(bid_text: str) -> list[dict]:
    """同一事项（工期 / 投标有效期 / 质保期 / 履约担保比例 / 投标保证金）在投标文件里出现多个不同取值
    （→ A003，兼给 A004）。业绩表里的工期是别的项目的，不算."""
    lines = (bid_text or "").splitlines()
    skip = _past_project_lines(lines)
    values: dict[str, list[tuple[float, str, int, str]]] = {}     # 事项 → [(换算后的值, 单位, 行号, 规范单位)]
    for i, raw in enumerate(lines):
        line = _clean(_IMG_MD_RE.sub("", raw))
        if not line or i + 1 in skip:
            continue
        for field, rx, family in _NUMERIC_FIELDS:
            for m in rx.finditer(line):
                # 事项与数值之间只允许冒号、「为 / 是 / 共」这类连接；隔着逗号、句号的不算
                window = re.sub(r"^[\s:：]*", "", line[m.end():m.end() + 40])
                head = re.split(r"[，。；、:：]", window, 1)[0]
                qs = _qtys(head)
                if not qs or qs[0][2] != family:
                    continue
                _family, factor, canon = _qty_family(qs[0][1])
                bucket = values.setdefault(field, [])
                entry = (qs[0][0] * factor, qs[0][1], i + 1, canon)
                if all(not _same_qty(e, entry) for e in bucket):   # 同一个值换了写法、重复出现，只留第一次
                    bucket.append(entry)
    out: list[dict] = []
    for field, bucket in values.items():
        if len(bucket) < 2:
            continue
        distinct = sorted(bucket, key=lambda e: e[2])
        shown_values = [f"{_fmt(v / _qty_family(u)[1])}{u}" for v, u, _ln, _c in distinct]
        shown = "；".join(f"{s}（第 {ln} 行）" for s, (_v, _u, ln, _c) in zip(shown_values, distinct[:4]))
        out.append(_precheck(
            PRECHECK_NUMERIC, ("A003", "A004"), f"「{field}」在投标文件里有 {len(bucket)} 个不同取值",
            shown + "。同一事项前后取值不同，以招标文件要求为准核对哪一处写错。",
            "投标文件 · 多处", shown, "统一为招标文件要求的数值，并检查所有出现位置。",
            [[field], shown_values + ["不一致", "不同", "前后"]],
            meta={"values": [[v, u, ln] for v, u, ln, _c in distinct]},
        ))
    return out[:_MAX_PER_SCANNER]


# ---- 招标文件要求提供的声明 / 承诺 / 材料，投标文件里检索得到吗 -----------------------

# 只认名字具体、靠模型自己想关键词容易搜不到的那几类；证书 / 执照 / 证明这类泛称由子代理自己核对
_COMMIT_TYPES = ("声明书", "声明函", "声明", "承诺书", "承诺函", "承诺", "保证书", "保证函", "保证", "说明书", "说明")
_OTHER_TYPES = ("廉洁自律书", "自查表", "申报表", "查询记录", "查询截图", "审计报告")
_REQ_DOC_RE = re.compile(
    r"(?P<verb>提供|提交|出具|附上|递交|随附|附)"
    r"(?P<gap>[^，。；、\n（）()【】\[\]]{0,14}?)"
    r"(?P<doc>[\u4e00-\u9fff]{0,14}?(?:" + "|".join(_COMMIT_TYPES + _OTHER_TYPES) + r"))(?!金)"
)
_NEG_BEFORE_RE = re.compile(r"(?:无需|无须|毋须|不必|不需要|不得|不可|可以不|可不|不予|不再|禁止|拒绝接受)\s*$")
# 不是对投标文件的要求：泛指（「对提交…的项目」）、转述（「规定 / 按 / 所」）、招标人 / 评标委员会的行为
_INDIRECT_BEFORE_RE = re.compile(r"(?:对|对于|所|规定|按|按照|依据|根据)\s*$")
_ISSUER_BEFORE_RE = re.compile(r"(?:招标人|招标代理|代理人|发包人|甲方|业主|评标委员会|监督部门)[^，。；]{0,6}$")
# 文种前面只有修饰语、没有具体事项的（「书面说明」「相关承诺」），以及只剩泛称的事项（「网站查询截图」）
_GENERIC_QUALIFIERS = {
    "", "相关", "有关", "相应", "必要", "上述", "有效", "原件", "复印件", "扫描件", "全部", "其它", "其他", "各种",
    "书面", "正式", "电子", "真实", "完整", "合法", "齐全", "本项目", "本工程", "该", "网站", "网页",
}
_QUALIFIER_PREFIX_RE = re.compile(r"^(?:上述|相关|有关|相应|各级|指定|以上|本项目|本工程)")
_FILLER_SPLIT_RE = re.compile(r"书面|情况|有关|相关|相应|专项|正式|的")


def _doc_core(doc: str, type_word: str) -> str:
    """文种前面的事项：「提供的无拖欠承诺书」→「无拖欠」；「相关网站的查询截图」→「网站」."""
    core = doc[:len(doc) - len(type_word)]
    core = re.sub(r"^(?:提供|提交|出具|附上|递交|随附|附)?(?:的|了)", "", core)
    core = re.sub(r"^(?:本|该|此项|上述|所述)", "", core).strip("的")
    return _QUALIFIER_PREFIX_RE.sub("", core)


_CONNECTOR_SPLIT_RE = re.compile(r"和|与|及|或")


def _concept_pieces(core: str) -> list[str]:
    """事项按修饰词切开，去掉否定前缀（「不分包」→ 也算「分包」）."""
    pieces: list[str] = []
    for piece in _FILLER_SPLIT_RE.split(core):
        piece = piece.strip("的")
        if len(piece) < 2:
            continue
        pieces.append(piece)
        stripped = re.sub(r"^(?:无|不|未|非)", "", piece)
        if len(stripped) >= 2 and stripped != piece:
            pieces.append(stripped)
    return pieces or [core]


def _concept_tokens(core: str) -> list[str]:
    """核对报告有没有提过这条要求：事项的各个说法，再按「和 / 与 / 及」拆开、长说法取末尾六个字
    （「单位及法定代表人签章」→「单位」「法定代表人签章」）."""
    tokens: list[str] = []
    for piece in _concept_pieces(core):
        tokens.append(piece)
        if len(piece) >= 8:
            tokens.append(piece[-6:])
        tokens.extend(p for p in _CONNECTOR_SPLIT_RE.split(piece) if len(p) >= 2)
    return list(dict.fromkeys(tokens))


def _doc_needles(core: str, type_word: str) -> list[str]:
    """在投标文件里检索哪些词：原文的全称、换了文种的写法（声明 ↔ 承诺 ↔ 说明）、去掉否定前缀的写法
    （「不分包声明书」→「分包声明」）."""
    if type_word == "廉洁自律书":
        return ["廉洁自律"]
    if type_word == "审计报告":
        return ["审计报告", "审计"]
    needles: list[str] = []
    for piece in _concept_pieces(core):
        variants = dict.fromkeys((type_word, "声明", "承诺", "保证", "说明")) if type_word in _COMMIT_TYPES \
            else (type_word,)
        needles.extend(piece + t for t in variants)
    return needles


def scan_required_documents(tender_text: str, bid_text: str) -> list[dict]:
    """招标文件里「须提供 / 提交 / 附 X 声明（承诺、说明、记录…）」类要求，投标文件全文检索不到的
    （→ A009，兼给 A012 承诺与声明检查）。检索不到不等于没提供（可能换了说法、可能是扫描件）——
    只列出来请子代理核实."""
    if not tender_text or not bid_text:
        return []
    recs, seen_chapter = _parse_lines((tender_text or "")[:_SCAN_CHAR_LIMIT].splitlines())
    bid_norm = _WS_RE.sub("", _IMG_MD_RE.sub("", bid_text or ""))
    out: list[dict] = []
    emitted: set = set()
    for r in recs:
        if seen_chapter and _OUT_CHAPTER_RE.search(r.chapter_title):
            continue
        text = r.text if r.kind == "para" else " ".join(c for c in (r.label, r.text) if c)
        for m in _REQ_DOC_RE.finditer(text):
            before = text[max(0, m.start() - 10):m.start()]
            if (_NEG_BEFORE_RE.search(before) or _INDIRECT_BEFORE_RE.search(before)
                    or _ISSUER_BEFORE_RE.search(before)):
                continue
            doc = m.group("doc")
            type_word = next(t for t in _COMMIT_TYPES + _OTHER_TYPES if doc.endswith(t))
            core = _doc_core(doc, type_word)
            if (core in _GENERIC_QUALIFIERS and type_word not in ("审计报告", "廉洁自律书")) or len(core) < 2:
                continue
            key = (type_word, core)
            if key in emitted:
                continue
            needles = _doc_needles(core, type_word)
            if not needles or any(n in bid_norm for n in needles):
                continue
            emitted.add(key)
            where = " · ".join(x for x in (r.chapter_label, r.section, f"第 {r.number} 条" if r.number else "") if x)
            # 依据从这句的开头引起（上一句的句号之后），到文种后 30 个字
            start = max(text.rfind(ch, 0, m.start()) for ch in "。；;\n") + 1
            snippet = _cut(text[start:m.end() + 30].strip(), 160)
            out.append(_precheck(
                PRECHECK_DOCUMENT, ("A009", "A012"),
                f"招标文件要求提供「{core + type_word}」，投标文件里没有检索到",
                f"「{snippet}」。程序按「{'」「'.join(needles[:3])}」在投标文件全文里没有找到；换了说法或是"
                f"扫描件的请以原文为准。",
                f"招标文件 · {where or '正文'}", snippet,
                "确认投标文件是否附了这份材料；没有的补上，换了说法的在报告里写明实际位置。",
                [_concept_tokens(core)],
                severity="minor",
                meta={"needles": needles, "line": r.idx + 1},
            ))
            if len(out) >= _MAX_PER_SCANNER:
                return out
    return out


# ---- 项目名称 / 编号一致性 ------------------------------------------------------

_NAME_LABELS = ("项目名称", "工程名称")
_NUMBER_LABELS = ("项目编号", "招标编号", "采购编号", "标段编号", "招标文件编号")
# 表里有这些行的，是业绩 / 类似项目表：里面的项目名称、工期都是别的项目的
_PAST_PROJECT_WORDS = re.compile(
    r"发包人|委托人|委托方|建设单位|合同价格|合同金额|中标价|中标金额|开工日期|竣工日期|获奖|监理单位|"
    r"设计单位|总承包单位|合同段"
)
_NAME_GENERIC = ("见投标人须知前附表", "见前附表", "项目名称）", "项目名称)")


def _norm_ident(value: str) -> str:
    return re.sub(r"[\s\*＿_（）()《》〈〉\-—–~·,，.。\"“”]+", "", str(value or ""))


def scan_name_number(tender_text: str, bid_text: str) -> list[dict]:
    """项目名称 / 招标（项目）编号：投标文件里的每一处取值与招标文件比对（→ A011）.

    招标文件的取值取出现最多的那个；投标文件里带「项目名称：」「（项目名称）」的行逐处比，业绩表里的
    不比。名称允许一边是另一边的子串（投标文件省略了"（一标段）"这类后缀的不算错）。
    """
    if not tender_text or not bid_text:
        return []
    t_lines = (tender_text or "").splitlines()
    expected = [
        (_NAME_LABELS, _most_common_ident(t_lines, _NAME_LABELS), False),
        (_NUMBER_LABELS, _most_common_ident(t_lines, _NUMBER_LABELS, ident=True), True),
    ]
    if not any(value for _labels, value, _ident in expected):
        return []
    lines = (bid_text or "").splitlines()
    skip = _past_project_lines(lines)
    out: list[dict] = []
    seen: set = set()
    for i, raw in enumerate(lines):
        line = _clean(_IMG_MD_RE.sub("", raw))
        if not line:
            continue
        for labels, value, ident in expected:
            if not value or (i + 1 in skip and not ident):
                continue
            exp_nv = _norm_ident(value)
            for label, found in _label_values(line, labels):
                nv = _norm_ident(found)
                if len(nv) < (4 if ident else 6) or any(g in found for g in _NAME_GENERIC) or (label, nv) in seen:
                    continue
                seen.add((label, nv))
                # 编号要完全相同；名称允许一边是另一边的子串（省略了"（一标段）"这类后缀的不算错）
                ok = nv == exp_nv or (not ident and (nv in exp_nv or exp_nv in nv))
                if ok:
                    continue
                out.append(_precheck(
                    PRECHECK_NAME_NUMBER, ("A011",),
                    f"投标文件「{label}」写作「{_cut(found, 40)}」，与招标文件不一致",
                    f"招标文件{label}为「{_cut(value, 40)}」。逐处核对：这一处是写错了，还是在引用别的项目（如业绩）。",
                    f"投标文件 第 {i + 1} 行", line[:300],
                    "统一为招标文件的项目名称 / 编号（逐字，含括号、年份、标段号）。",
                    # 报告里要出现写错的那个（名称取末尾六个字），只说"与招标文件一致"不算核对了这一处
                    [[nv]] if ident else [[nv[-6:]]],
                    meta={"expected": value, "value": nv},
                ))
    return out[:_MAX_PER_SCANNER]


def _most_common_ident(lines: list[str], labels: tuple, *, ident: bool = False) -> str:
    """招标文件里「项目名称：X」「| 项目名称 | X |」出现最多的取值（原文写法）."""
    counts: dict[str, list] = {}       # 归一后的取值 → [次数, 原文]
    for raw in lines:
        for _label, value in _label_values(_clean(raw), labels):
            nv = _norm_ident(value)
            if len(nv) >= (4 if ident else 6) and not any(g in value for g in _NAME_GENERIC):
                slot = counts.setdefault(nv, [0, value])
                slot[0] += 1
    if not counts:
        return ""
    return max(counts.values(), key=lambda s: s[0])[1]


def _label_values(line: str, labels: tuple) -> list[tuple[str, str]]:
    """一行里的「标签：取值」「| 标签 | 取值 |」「X（项目名称）」."""
    out: list[tuple[str, str]] = []
    for label in labels:
        for m in re.finditer(re.escape(label) + r"\s*[:：]\s*([^\n|]{6,80})", line):
            out.append((label, m.group(1).strip(" *")))
        for m in re.finditer(re.escape(label) + r"\s*\|\s*([^|]{6,80})\|", line):
            out.append((label, m.group(1).strip(" *")))
        for m in re.finditer(r"([\u4e00-\u9fff0-9（）()A-Za-z\-]{6,60}?)\s*[（(]" + re.escape(label) + r"[)）]", line):
            out.append((label, m.group(1).strip(" *,， ")))
    return out


# ---- 模板残留 ------------------------------------------------------------------

_RESIDUE_PATTERNS = (
    ("斜杠 / 空括号占位", re.compile(
        r"(?<![\w/])/\s*[（(]\s*[^）)\n]{1,14}[)）]"
        r"|[（(]\s*(?:大写|小写|¥\s*|人民币\s*(?:大写|小写)?|金额|盖章|签字|名称)\s*[)）]"
        r"|[（(]\s*[)）]"
        r"|[：:]\s*[（(]\s*[^）)\n]{2,16}[)）]\s*[。．.]?\s*$")),
    ("字母 / 叉号占位", re.compile(r"[XxＸｘ×*＊]{3,}")),
    ("待处理标记", re.compile(
        r"【待[^】]{0,12}】|\[待[^\]]{0,12}\]|待填写|待补充|待完善|TODO|TBD|此处填写|此处附|请填写|请输入|"
        r"填写说明|示例[:：]|样例")),
    ("下划线空白", re.compile(r"[_＿]{4,}")),
    ("文件名残留", re.compile(r"(?=[^\s]*[\u4e00-\u9fff])[\w\-\u4e00-\u9fff（）()]{4,}\.(?:docx?|xlsx?|pdf|jpe?g|png)\b")),
)
# 报告里可能用的别的说法（核对报告有没有提过这一处）
_RESIDUE_WORDS = {
    "斜杠 / 空括号占位": ("占位", "括号", "留空", "未填"),
    "字母 / 叉号占位": ("叉号", "星号", "占位"),
    "待处理标记": ("待填", "待补", "模板", "提示文字", "占位"),
    "下划线空白": ("下划线", "空白线", "未填", "留空"),
    "文件名残留": ("文件名", "残留"),
}
# 几处合在一条时的说法
_RESIDUE_WORDS_MULTI = ("占位", "括号", "留空", "未填", "下划线", "空白", "模板", "待填", "文件名", "残留")
_RESIDUE_FIX_MULTI = (
    "按招标文件格式把这一段填全（名称 / 金额 / 日期 / 签字），模板提示文字和不适用的占位行删掉；"
    "确无内容的写「无」或「/」并注明。"
)
# 相隔不超过这么多行的几处残留合成一条（一份没填的表格、授权委托书不拆成好几条）
_RESIDUE_GROUP_GAP = 4
_RESIDUE_FIX = {
    "斜杠 / 空括号占位": "按招标文件格式把这一处填全（名称 / 金额 / 日期 / 签字），没有内容的写「无」或「/」并注明。",
    "字母 / 叉号占位": "把占位符换成实际内容，或删掉不适用的整行。",
    "待处理标记": "删掉模板里的提示文字，填上实际内容。",
    "下划线空白": "在空白线上填写内容；确无内容的写「无」。",
    "文件名残留": "删掉残留的文件名 / 附件说明，改成正文的表述。",
}


def _blank_after(after: str) -> bool:
    """提示语括号后面是空的（「（大写） 元」「（盖章）」），还是已经填了内容（「（大写） 捌万元整」）."""
    rest = re.sub(r"^[\s:：]+", "", after[:12])
    return not rest or rest[0] in "元¥（(）)，,。;；的"


_NONE_MARKS = {"无", "/", "略", "不适用", "否", "见附件", "见附表", "见扫描件"}


# 签字 / 盖章类提示语是电子招投标系统的固定格式（签名是图片或电子签名，正文里看不出来），归 E001 按图片核对
_SIGN_HINT_RE = re.compile(r"电子签名|电子签章|电子印章|签字|签章|签名|盖章|公章|手印")


def _residue_hits(line: str) -> list[tuple[str, str]]:
    """一行里的模板残留。「（大写） 捌万捌仟元整」这种括号后面已经填了内容的提示语不算，
    「（无）」「（/）」这类写明"此项不适用"的不算，签字盖章类提示语不算."""
    hits: list[tuple[str, str]] = []
    for label, rx in _RESIDUE_PATTERNS:
        for m in rx.finditer(line):
            hit = m.group(0).strip()
            if hit.startswith((":", "：")):
                hit = hit.lstrip("：: ")
            if label == "斜杠 / 空括号占位":
                inner = re.sub(r"^[（(]|[)）]", "", hit.strip("/ ")).strip()
                if inner in _NONE_MARKS or _SIGN_HINT_RE.search(inner):
                    continue
                if not hit.startswith("/") and hit not in ("（）", "()") and not _blank_after(line[m.end():]):
                    continue
            hits.append((label, hit))
    return hits


def _residue_core(hit: str, label: str) -> str:
    """这一处残留在报告里可能怎么写：括号 / 斜杠 / 占位符里面的字，文件名取主干."""
    if label == "文件名残留":
        return hit.split(".")[0][:10]
    return _cut(hit.strip("/（）() *_×＊：: "), 8)


def scan_template_residue(bid_text: str) -> list[dict]:
    """投标文件里的模板残留：斜杠 / 空括号占位、XXX、待填写、下划线空白、文件名（→ A001，兼给 A013）.

    图片的 markdown 先去掉（alt 里的文件名不算）。相邻几行内的几处合成一条（整份授权委托书没填的，
    不拆成好几条）；同一种残留在一篇里反复出现的（每张表末尾的同一个空括号）也合成一条。
    """
    found: list[tuple[int, str, list[tuple[str, str]]]] = []
    for i, raw in enumerate((bid_text or "").splitlines()):
        line = _plain(_IMG_MD_RE.sub("", raw))
        if not line or len(line) < 2:
            continue
        hits = _residue_hits(line)
        if hits:
            found.append((i + 1, line, hits))
    runs: list[list] = []
    for item in found:
        if runs and item[0] - runs[-1][-1][0] <= _RESIDUE_GROUP_GAP:
            runs[-1].append(item)
        else:
            runs.append([item])
    groups: list[list] = []
    index: dict[tuple, int] = {}
    for run in runs:
        signature = tuple(h for _ln, _l, hs in run for _label, h in hs)
        if signature in index:
            groups[index[signature]].extend(run)
        else:
            index[signature] = len(groups)
            groups.append(list(run))
    out: list[dict] = []
    for g in groups:
        first_ln, first_line, first_hits = g[0]
        last_ln = g[-1][0]
        # 每行去重后的残留（一行里同一个占位出现几次只列一次）
        per_line = [(ln, list(dict.fromkeys(h for _label, h in hs))) for ln, _l, hs in g]
        flat = [(ln, hit, label) for ln, _l, hs in g for label, hit in hs]   # (行号, 残留, 类别)
        total = sum(len(hs) for _ln, hs in per_line)
        contiguous = all(b[0] - a[0] <= _RESIDUE_GROUP_GAP for a, b in zip(g, g[1:]))
        cores = list(dict.fromkeys(c for c in (_residue_core(h, label) for _ln, h, label in flat) if c))
        if len(flat) == 1:
            hit = flat[0][1]
            label = flat[0][2]
            at = first_line.find(hit)
            snippet = _cut(first_line[max(0, at - 24):at + len(hit) + 24], 80)
            title = f"疑似模板残留（{label}）：「{_cut(hit, 20)}」"
            detail = f"{snippet}。"
            where = f"投标文件 第 {first_ln} 行"
            fix, words = _RESIDUE_FIX[label], _RESIDUE_WORDS[label]
        elif len(g) == 1:
            title = f"第 {first_ln} 行有 {total} 处疑似模板残留"
            detail = "；".join(f"「{_cut(h, 20)}」（{label}）" for _ln, h, label in flat[:6]) + "。"
            where = f"投标文件 第 {first_ln} 行"
            fix, words = _RESIDUE_FIX_MULTI, _RESIDUE_WORDS_MULTI
        elif contiguous:
            title = f"第 {first_ln}–{last_ln} 行有 {total} 处疑似模板残留"
            detail = "；".join(
                f"第 {ln} 行" + "".join(f"「{_cut(h, 20)}」" for h in hs[:3]) + ("…" if len(hs) > 3 else "")
                for ln, hs in per_line[:5]
            ) + "。"
            where = f"投标文件 第 {first_ln}–{last_ln} 行"
            fix, words = _RESIDUE_FIX_MULTI, _RESIDUE_WORDS_MULTI
        else:
            line_list = "、".join(str(ln) for ln in [x[0] for x in g][:6]) + ("…" if len(g) > 6 else "")
            title = f"第 {line_list} 行有 {total} 处同样的模板残留"
            detail = f"「{_cut(flat[0][1], 20)}」等出现在第 {line_list} 行。"
            where = "投标文件 · 多处"
            fix, words = _RESIDUE_FIX_MULTI, _RESIDUE_WORDS_MULTI
        out.append(_precheck(
            PRECHECK_RESIDUE, ("A001", "A013"),
            title, detail, where,
            first_line[:300], fix,
            [cores + list(words)] if cores else [list(words)],
            severity="minor",
            meta={"label": first_hits[0][0], "hits": [h for _ln, h, _l in flat][:8], "lines": [x[0] for x in g]},
        ))
        if len(out) >= _MAX_PER_SCANNER:
            break
    return out


# ---- 近似重复的段落 ------------------------------------------------------------

_N_GRAM = 5
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _ngrams(text: str, n: int = _N_GRAM) -> set:
    s = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", text or "")
    return {s[i:i + n] for i in range(len(s) - n + 1)}


def scan_duplicate_paragraphs(bid_text: str, *, max_pairs: int = 5, min_len: int = 80) -> list[dict]:
    """投标文件里内容近似重复的段落（→ A013）：同一份承诺书出现两次、整段文字被复制到另一章。
    网址、编号这类没有汉字的行不算."""
    paras: list[tuple[int, str]] = []
    for i, raw in enumerate((bid_text or "").splitlines()):
        s = _clean(_IMG_MD_RE.sub("", raw))
        if s.startswith(("|", "#")) or len(s) < min_len or len(_CJK_RE.findall(s)) < len(s) * 0.5:
            continue
        paras.append((i + 1, s))
        if len(paras) >= 800:
            break
    sigs = [_ngrams(s) for _ln, s in paras]
    pairs: list[tuple[float, int, int]] = []
    for a in range(len(paras)):
        for b in range(a + 1, len(paras)):
            A, B = sigs[a], sigs[b]
            if not A or not B:
                continue
            inter = len(A & B)
            if inter * 2 < min(len(A), len(B)):
                continue
            sim = max(inter / len(A | B), inter / min(len(A), len(B)))
            if sim >= 0.8:
                pairs.append((sim, a, b))
    pairs.sort(reverse=True)
    out: list[dict] = []
    used: set = set()
    for sim, a, b in pairs:
        if a in used or b in used:
            continue
        used.update((a, b))
        out.append(_precheck(
            PRECHECK_DUPLICATE, ("A013",),
            f"第 {paras[a][0]} 行与第 {paras[b][0]} 行两段内容近似重复",
            f"（相似度 {sim:.0%}）{_cut(paras[a][1], 60)}",
            f"投标文件 第 {paras[a][0]} 行、第 {paras[b][0]} 行", paras[a][1][:300],
            "确认是否重复粘贴；重复的删掉一处，两处本该不同的（项目名称 / 日期 / 金额）改正。",
            [[_cut(re.sub(r"[^\u4e00-\u9fff]", "", paras[a][1])[:10], 10), "重复"]],
            severity="minor",
            meta={"lines": [paras[a][0], paras[b][0]], "similarity": round(sim, 3)},
        ))
        if len(out) >= max_pairs:
            break
    return out


# ---------------------------------------------------------------------------
# 入口：读文件、按勾选的规则筛选
# ---------------------------------------------------------------------------

def _read_all(docs: Iterable[tuple[str, str]] | None, what: str) -> list[tuple[str, str]]:
    """[(文件名, 路径)] → [(文件名, 解析结果全文)]；读不了的跳过."""
    parts: list[tuple[str, str]] = []
    for name, path in (docs or []):
        try:
            parts.append((name, Path(path).read_text(encoding="utf-8", errors="replace")))
        except Exception as e:  # noqa: BLE001 — 读不了就不扫这个文件
            logger.warning("[Precheck] cannot read %s doc %s: %s", what, name, e)
    return parts


def build_prechecks(
    tender_docs: Iterable[tuple[str, str]] | None,
    bid_docs: Iterable[tuple[str, str]] | None = None,
    selected_rules: Iterable[str] | None = None,
) -> list[dict]:
    """读招标 / 投标文件的解析结果，跑全部扫描器，返回预检条目.

    tender_docs / bid_docs：[(文件名, 解析后的 markdown 路径)]。selected_rules：用户勾选的规则文档名；
    None = 不过滤。目标规则一个都没勾选的扫描器直接跳过；单个文件读不了、单个扫描器出错只是少它的
    线索，不抛异常。
    """
    allowed = None if selected_rules is None else {rule_code_of(r) for r in selected_rules}
    tender_files = _read_all(tender_docs, "tender")
    bid_files = _read_all(bid_docs, "bid")
    tender = "\n\n".join(t for _n, t in tender_files)[:_SCAN_CHAR_LIMIT]
    bid = "\n\n".join(t for _n, t in bid_files)[:_SCAN_CHAR_LIMIT]
    out: list[dict] = []

    def run(rules: tuple, fn, *args) -> None:
        if allowed is not None and not (set(rules) & allowed):
            return
        try:
            out.extend(p for p in fn(*args) if allowed is None or set(p["target_rules"]) & allowed)
        except Exception as e:  # noqa: BLE001 — 一个扫描器出错不影响其它扫描器
            logger.warning("[Precheck] scanner %s failed: %s", getattr(fn, "__name__", "rejection"), e, exc_info=True)

    def rejection() -> list[dict]:
        items: list[dict] = []
        for name, text in tender_files:
            items.extend(to_precheck(e) for e in scan_rejection_clauses(text[:_SCAN_CHAR_LIMIT], source=name))
        return items

    run(("A009",), rejection)
    run(("B001",), scan_finance_tables, bid, tender)
    run(("A004",), scan_appendix_units, bid, tender)
    run(("A003", "A004"), scan_numeric_consistency, bid)
    run(("A009", "A012"), scan_required_documents, tender, bid)
    run(("A011",), scan_name_number, tender, bid)
    run(("A001", "A013"), scan_template_residue, bid)
    run(("A013",), scan_duplicate_paragraphs, bid)
    return out
