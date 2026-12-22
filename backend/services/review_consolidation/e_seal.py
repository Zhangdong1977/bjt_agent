# -*- coding: utf-8 -*-
"""「上传后在平台加盖 CA 电子签章」流程下的签章结论守卫（2026-12-21 复盘 50 号 §三）.

现象：招标文件规定投标文件用平台「投标文件制作工具 / 投标客户端」制作、上传后（或制作时）
逐页加盖 CA 数字证书电子签（印）章——送审的 Word / PDF 草稿里本来就不该有单位章。E001 子代理
只看规则 md「公章 / 签字是否齐全」，照报「未加盖公章」并按判定表升成 critical + 涉废标：
`0b776e0e` 25 条 critical 无一定级恰当（E001 16 条属此类），上期 `c08d1a37` 同类 3 条。

口径（与 46 号「只能判无法确认」同一思路，规则 md + 本守卫两道）：

- 招标文件解析文本命中「平台后置签章」流程：出现投标人给投标文件盖电子签章的字样，且出现制作工具、
  投标客户端、加密后生成 .etnd / .EJYTF、逐页加盖电子签章、签章并加密等流程线索。合同双方电子签约、
  招标人自己提交的电子签章文件、澄清说明文件的电子签章不算；项目层面写明不走电子签章的
  （「不需要 CA 数字证书」「暂不进行电子签章」「上传纸质盖章扫描件」——军队采购网通用正文之后
  项目专用文件里的写法）直接判否；
- 本次任务的 E001 识图工具调用里没有检出投标人印章、也没有看到 PDF 签章注释——说明送审的是未签章
  的草稿；文件里已经有章的，缺章结论照旧（那是真的漏盖）；
- 行是 E001 的「未盖章」类或「未签字」类结论。

「未加盖公章 / 仅签字未盖章 / 签章缺失」类（单位章）：降为 minor、不涉废标、不标待确认；
「未签字 / 签字栏空白」类：委托代理人签字多数要求线下手写后扫描插入，不能一概当流程性放过——
不再定 critical（最多 major）、不涉废标、标待确认并写明原因。只降不删，报告说明里留一句。
任何异常都由调用方兜住（只是不降级）。
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

__all__ = [
    "apply_e_seal_process_guard",
    "bid_has_platform_seals",
    "e_seal_note",
    "find_e_seal_clause",
    "is_e_seal_process_tender",
    "load_tender_text",
]

_WS_RE = re.compile(r"\s+")

# 电子签章类字样。带 CA 的只认「签章 / 印章」这类名词（「CA 签字确认」「CA 签到」是开标后的动作，不是签章）；
# 不带 CA 的（电子签章、电子印章）要另见流程线索才算
_E_SEAL_STRONG_RE = re.compile(
    r"CA\s*(?:(?:数字证书|证书|密钥|锁)\s*)?(?:电子\s*)?(?:签章|印章|签[（(]印[)）]章)"
)
_E_SEAL_PLAIN_RE = re.compile(
    r"电子签章|电子印章|电子公章|电子签[（(]印[)）]章|电子签(?:名)?章|数字证书电子签名"
)
# 流程线索：制作工具 / 客户端、加密后生成平台格式文件、逐页加盖电子签章、上传后加盖、签章并加密……
# 「逐页加盖」只认电子签章对象——「逐页加盖公章（鲜章）」是纸质盖章
_PROCESS_CUE_RE = re.compile(
    r"投标文件制作工具|响应文件制作工具|投标客户端|采购客户端|制作工具.{0,12}制作|"
    r"加密后生成|生成\s*\.?\s*(?:etnd|ejytf)|\.ejytf|\.etnd|"
    r"逐页(?:加盖|盖|签章|盖章|签)[^。；;，,]{0,8}?(?:电子|CA|数字证书)|"
    r"上传后(?:加盖|签章|盖章|签署)|(?:扫描件|PDF格式?|主文件).{0,20}上传后|"
    r"签章和加密|签章、加密|加密并提交|签章.{0,6}加密|"
    r"制作加盖电子签章的文件|电子(?:投标|响应)文件须.{0,12}电子签章|"
    r"(?:投标|响应)文件[^。；;｜|]{0,24}(?:采用|使用|加盖)[^。；;，,]{0,12}电子签|"
    r"对(?:投标|响应)文件进行文件加密"
)
# 线索前面紧挨着的否定（「无需…签章和加密」）
_NEG_BEFORE_RE = re.compile(r"(?:暂不|无需|不需|不必|不得|不再|不)[^。；;，,]{0,8}$")
# 项目层面写明不走电子签章：「只对投标文件进行密码加密，暂不进行电子签章」「本项目设置不需要CA数字证书」。
# 否定词与宾语之间只容许「进行 / 办理 / 使用」这类动词——「无需逐页电子签章」否定的是「逐页」，不算
_NO_E_SEAL_RE = re.compile(
    r"(?:暂不|无需|不需要|不需|不必|不再|不进行|不采用|不使用|不要求)(?:(?:进行|办理|使用|采用|实行|予以|加盖|再|另行)*)"
    r"(?:电子签[章印]|电子印章|CA\s*数字?证书|CA锁|数字证书)"
)
# 否定只针对暗标、某一册、公示版等局部的（「暗标部分不得进行电子签章」「XML 格式，不需要加盖电子签章」）
# 不算项目层面的否定
_SCOPED_NEG_RE = re.compile(
    r"(?:暗标|技术标|匿名|价格文件|报价文件|公示版|清单|XML|第[一二三四五六七八九十\d]+册)[^。；;]*$"
)
_PAPER_SCAN_RE = re.compile(r"上传(?:纸质|加盖公章的|盖章的|签字盖章的|签字签章齐全的)[^。；;，,]{0,6}扫描件")
# 不是投标人给投标文件盖的章：招标人自己提交的电子签章文件、澄清说明文件、评标报告
_NON_BID_CONTEXT_RE = re.compile(
    r"招标[（(]?[）)]?人|采购[（(]?[）)]?人|澄清|质疑|投诉|评审报告|评标报告|评标委员会|评审委员会"
)
# 上述语境只看命中处所在的那一句（上一个句读 / 表格竖线之后，最多回看 60 字）。连带上一句一起看的版本
# 试过：会把「2.6“电子签章”指可通过…客户端软件正确读取签章信息」这类定义句误伤（上一句在讲质疑），不用
_NON_BID_CONTEXT_SPAN = 60
_SENTENCE_DELIM = "。；;｜|"
_TENDER_TEXT_MAX_CHARS = 3_000_000

# E001 结论里「单位章缺失」类：章在平台加盖，草稿里没有是流程使然
_SEAL_MISSING_RE = re.compile(
    r"未加盖|未盖(?!章要求)|未签章|漏盖|"
    r"(?:均|皆|全部|都)?无(?:任何)?(?:单位|企业|公司)?(?:电子)?(?:公章|印章|签章)|"
    r"缺少[^，,。；;]{0,10}?(?:公章|盖章|签章|章)|"
    r"未提供[^，,。；;]{0,8}?盖|"
    r"(?:签章|签字盖章|签字和盖章|签字或盖章|盖章|公章)[^。；;]{0,6}?(?:缺失|不全|不完整|遗漏|不齐|空白)|"
    r"(?:签章|签字盖章|签字和盖章|签字或盖章|盖章|公章)[^。；;]{0,8}?仅[^，,。；;]{0,6}?签(?:名|字)(?!章)"
)
# 「签字缺失」类：委托代理人签字多数要求线下手写后扫描插入，不能一概当流程性放过
_SIGNATURE_MISSING_RE = re.compile(
    r"未签(?!章|订|署)|漏签|无(?:手写)?签(?:名|字)|"
    r"(?:签字|签名)(?:处|栏|页|人|者)?[^，,。；;]{0,4}?空白|"
    r"(?:签字|签名)(?:处|栏|页)?[^。；;]{0,6}?(?:缺失|不全|不完整|遗漏|不齐)|"
    r"缺少[^，,。；;]{0,10}?签(?:名|字)|"
    r"仅(?:提供|有|留|附|见)?(?:一张|1张|一个|一枚|1个)签(?:名|字)|"
    r"未提供[^，,。；;]{0,8}?签"
)

_SEAL_FIX = "签章在电子平台完成：生成正式投标文件时请确认所有落款逐页加盖单位电子签章、法定代表人（或委托代理人）电子签名"
_SIGNATURE_FIX = (
    "对照招标文件签章条款确认签字方式：单位章与法定代表人签字可在平台用 CA 电子签章完成；"
    "委托代理人签字通常须线下手写后扫描插入。生成正式投标文件前确认各签字栏已按要求签署"
)
_SIGNATURE_CONFIRM_REASON = (
    "招标文件规定投标文件在电子平台加盖电子签章，签字栏空白可能是流程尚未进行；"
    "但委托代理人签字通常须线下手写后扫描插入，请对照招标文件签章条款确认"
)


def is_e_seal_process_tender(text: str) -> Optional[str]:
    """招标文件解析文本是否规定了「平台后置签章」流程；是则返回命中的条款摘录（一行），否则 None."""
    if not text:
        return None
    flat = _WS_RE.sub("", text)
    if _project_opts_out(flat) or _PAPER_SCAN_RE.search(flat):
        return None
    cues = [
        match.start()
        for match in _PROCESS_CUE_RE.finditer(flat)
        if not _NEG_BEFORE_RE.search(flat[max(0, match.start() - 12): match.start()])
    ]
    if not cues:
        return None
    terms = [
        match
        for match in list(_E_SEAL_STRONG_RE.finditer(flat)) + list(_E_SEAL_PLAIN_RE.finditer(flat))
        if not _NON_BID_CONTEXT_RE.search(_clause_before(flat, match.start()))
    ]
    if not terms:
        return None
    # 摘录取离流程线索最近的那个签章字样（同一份文件里零散提法也有，真正的签章流程条款在制作工具 / 逐页加盖那句旁边）
    hit = min(terms, key=lambda match: min(abs(match.start() - cue) for cue in cues))
    return _excerpt(flat, hit.start())


def _clause_before(flat: str, pos: int, *, sentences: int = 1) -> str:
    """命中处之前、同一句的文字（sentences=2 时连同上一句），每句最多回看 _NON_BID_CONTEXT_SPAN 字."""
    window = max(0, pos - _NON_BID_CONTEXT_SPAN * sentences)
    start, end = pos, pos
    for _ in range(sentences):
        cut = max((flat.rfind(delim, window, end) for delim in _SENTENCE_DELIM), default=-1)
        if cut < 0:
            start = window
            break
        start, end = cut + 1, cut
    return flat[start:pos]


def _project_opts_out(flat: str) -> bool:
    for match in _NO_E_SEAL_RE.finditer(flat):
        if _SCOPED_NEG_RE.search(_clause_before(flat, match.start())):
            continue
        return True
    return False


def _excerpt(flat: str, pos: int, *, before: int = 70, after: int = 90) -> str:
    """命中处所在的原文片段：从本句（表格里是本格）开头起、在句号处结束."""
    start = max(0, pos - before)
    end = min(len(flat), pos + after)
    for delim in _SENTENCE_DELIM:
        cut = flat.rfind(delim, start, pos)
        if cut >= 0:
            start = max(start, cut + 1)
    cut = flat.find("。", pos, end)
    if cut >= 0:
        end = cut + 1
    return ("…" if start > 0 else "") + flat[start:end] + ("…" if end < len(flat) else "")


def load_tender_text(tender_docs: list) -> str:
    """把项目下招标文件的解析全文读成一个字符串（相对路径按工作区根解析）；读不到的跳过."""
    parts: list[str] = []
    for doc in tender_docs or []:
        try:
            path = doc[2] if len(doc) > 2 else None
            if not path:
                continue
            candidate = Path(str(path))
            if not candidate.is_absolute() and not candidate.is_file():
                from backend.config import get_settings

                candidate = Path(get_settings().workspace_path) / candidate
            parts.append(candidate.read_text(encoding="utf-8", errors="replace"))
        except Exception as e:  # noqa: BLE001 — 读不到只是不做这一道守卫
            logger.warning("[Consolidation] e-seal guard: tender markdown unreadable: %s", e)
    return "\n".join(parts)[:_TENDER_TEXT_MAX_CHARS]


def find_e_seal_clause(tender_docs: list) -> Optional[str]:
    return is_e_seal_process_tender(load_tender_text(tender_docs))


def bid_has_platform_seals(tool_calls: list) -> bool:
    """E001 的工具调用里出现过 PDF 签章注释（解析落图 page_N_annot_K.png 或「【PDF签章注释】」行）：
    送审的是已经在平台上盖过章的文件，缺章结论照旧."""
    for call in tool_calls or []:
        try:
            blob = json.dumps(call.get("arguments") or {}, ensure_ascii=False) + str(call.get("result") or "")
        except Exception:  # noqa: BLE001 — 记录不成 JSON 只是当没看到
            continue
        if "PDF签章注释" in blob or "_annot_" in blob:
            return True
    return False


def _missing_kind(text: str) -> Optional[str]:
    if _SEAL_MISSING_RE.search(text):
        return "seal"
    if _SIGNATURE_MISSING_RE.search(text):
        return "signature"
    return None


def apply_e_seal_process_guard(rows: list, clause: str) -> list:
    """处理 E001 的「缺章 / 缺签字」类行，返回处理过的行.

    单位章缺失类降为 minor、不涉废标、不标待确认；签字缺失类不再定 critical（最多 major）、不涉废标、
    标待确认。已是一般问题的行只打标.
    """
    handled: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict) or row.get("hint") or (row.get("rule_code") or "").upper() != "E001":
            continue
        text = str(row.get("title") or "") or str(row.get("problem") or "")
        kind = _missing_kind(text)
        if not kind:
            continue
        row["e_seal_process"] = True
        row["e_seal_kind"] = kind
        row["rejection_related"] = False
        if row.get("severity") in (None, "minor"):
            continue
        if kind == "signature":
            if row["severity"] == "critical":
                row["severity_before_e_seal"] = "critical"
                row["severity"] = "major"
                row["severity_source"] = "e_seal_process"
                row["severity_inherited"] = False
            if not row.get("needs_confirmation"):
                row["needs_confirmation"] = True
                row["confirm_reason"] = _SIGNATURE_CONFIRM_REASON
            if not row.get("fix"):
                row["fix"] = _SIGNATURE_FIX
            handled.append(row)
            continue
        row["severity_before_e_seal"] = row.get("severity")
        row["severity"] = "minor"
        row["severity_source"] = "e_seal_process"
        row["severity_inherited"] = False
        row["needs_confirmation"] = False
        row["confirm_reason"] = None
        if not row.get("fix"):
            row["fix"] = _SEAL_FIX
        handled.append(row)
    return handled


def e_seal_note(clause: str, handled: list) -> str:
    """报告说明里的一句话：写明招标文件条款、降为一般问题的条数、改为待确认的条数."""
    seal = sum(1 for row in handled if row.get("e_seal_kind") == "seal")
    signature = sum(1 for row in handled if row.get("e_seal_kind") == "signature")
    parts = [f"招标文件规定投标文件在电子平台加盖电子签章（{clause.strip('…')[:120]}）：送审稿尚未签章属正常流程"]
    if seal:
        parts.append(f"{seal} 条「未盖章」类结论已按一般问题列出")
    if signature:
        parts.append(
            f"{signature} 条「未签字 / 签字栏空白」类结论改为待确认（委托代理人签字通常须线下手写后扫描插入，"
            f"请对照招标文件签章条款核实）"
        )
    parts.append("请在生成正式投标文件时确认逐页加盖")
    return "；".join(parts)
