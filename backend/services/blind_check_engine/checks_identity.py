"""身份线索类检查（语义类）：投标人名称、汉字间夹带的字母 / 符号暗号、额外敏感关键词。

任务 19（doc/workspace/49 §4.10「投标人名称（语义）」）。前两项要靠模型研判，登记成 ``CheckSpec.model_func``
（协程 ``(document, results, value, context) -> CheckResult``，``context`` 是 ``runner.ModelContext``）；额外敏感
关键词是纯文字匹配（同步函数，不调模型）。要求的机器值都是开关（``True`` 才检查；开关为「否」由 runner 记未检查），
额外敏感关键词是关键词列表。

**取材**（:func:`collect_units`）：正文故事里的全部段落（含表格内文字、封面、目录、标题——身份线索可能出现在任何地方，
所以不按段落归类筛）+ 文本框 + 页眉页脚 + 脚注尾注 + 文档属性（作者、最后修改者、单位、负责人、标题、主题、关键词、备注、
类别、自定义属性）。批注文字不扫（批注本身由「不得出现批注」整条报）。文档属性排在最前：暗标评审里「文档属性里带着
公司名」是最常见的泄密方式之一，文档超过研判上限时也必须看到它。

**研判流程**（no_bidder_name）：按段落装块（每块不超过 :data:`CHUNK_CHARS` 个字符，单段超长按续段拆），逐块交模型
（关闭思考，只要一个 JSON）；模型给出的每一处线索都要回到原文核对——摘录在该段落里逐字找得到才采信，找不到的丢弃并计数
写进覆盖说明；每个段落合并成一条违规记录。手机号、邮箱另按规则直接算「联系方式」线索（不依赖模型）。

**no_cipher_mark**：先用规则取候选——汉字之间（可隔空格）夹带的英文字母串或非常用标点的图形符号，字母加数字的组合
（GB50300、C30）不在候选里；只把含候选的段落交模型判是不是暗号，模型给的暗号必须是该段候选之一才采信。没有候选时不调模型。

**否定语境**：提示词里明确排除「引用招标要求」的句子（「不得出现投标人名称」「以投标人名称命名」是在陈述要求）；
额外敏感关键词与规则识别的联系方式另用句子级规则排除（:func:`in_negation_context`）。

**需人工确认的来源**：模型研判没完成的块（调用失败、返回无法解析）涉及的段落，超过研判上限（:data:`MAX_CHUNKS`）没看的
段落，以及一个检查项的模型研判总用时超过 :data:`MODEL_ITEM_TIME_BUDGET_SECONDS` 之后没再交给模型的段落——都计入
``undetermined``，覆盖说明写明是哪一部分；有违规时照样不通过并注明。模型没得出结论时**不判通过**。

**取消**：块与块之间看 ``context.cancel_event``，单次调用期间与取消信号竞速；被取消抛 ``runner.SchemeCheckCancelled``。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import unicodedata
import weakref
from collections import Counter
from dataclasses import dataclass
from typing import Any, Optional

from backend.services.blind_check_docx.classify import ClassificationResults
from backend.services.blind_check_docx.model import MARKER_CHARS, DocxDocument, Paragraph
from backend.services.blind_check_engine.checks_page import effective_parts
from backend.services.blind_check_engine.checks_traces import IDENTITY_FIELDS, document_violation
from backend.services.blind_check_engine.scope import EXCERPT_MAX_CHARS, location_of, story_name
from backend.services.blind_check_engine.types import (
    DETAIL_MAX_CHARS,
    DISPLAY_MAX_CHARS,
    LOCATION_MAX_CHARS,
    MAIN_STORY,
    CheckResult,
    Violation,
    clip,
)

#: 一块最多装入的文字量（字符数；按段落装，不拆段——单段超长的按续段拆）
CHUNK_CHARS = 6000
#: 一个检查项最多研判多少块；超过的部分不看，落需人工确认并写明覆盖范围
MAX_CHUNKS = 60
#: 单次模型调用的超时（秒）与等限流令牌的最长时间（秒）
MODEL_CALL_TIMEOUT_SECONDS = 120.0
RATE_LIMIT_WAIT_SECONDS = 30.0
#: 一个检查项的模型研判总用时预算（秒）：超过后剩下的块不再交给模型（模型变慢时不让一个任务占着 worker 几个小时），
#: 没看的部分写进覆盖说明、落需人工确认
MODEL_ITEM_TIME_BUDGET_SECONDS = 600.0
#: 用量流水 ``raw_usage._scene``：区分这一项的模型调用
USAGE_SCENE = "blind_check_identity"

#: 要扫文字的故事：正文、文本框、页眉页脚、脚注尾注（批注不在内）
IDENTITY_STORIES: tuple[str, ...] = (MAIN_STORY, "textbox", "header", "footer", "footnote", "endnote")

#: 文档属性里可能带身份信息的项：(对象, 属性名, 中文名)。前四项与任务 18 的「检查文档作者 / 单位」相同
PROPERTY_FIELDS: tuple[tuple[str, str, str], ...] = IDENTITY_FIELDS + (
    ("core_properties", "title", "标题"),
    ("core_properties", "subject", "主题"),
    ("core_properties", "keywords", "关键词"),
    ("core_properties", "description", "备注"),
    ("core_properties", "category", "类别"),
)

#: 线索类型 → 中文名（模型输出的 ``type``；不认识的按「其它身份线索」）
CLUE_TYPES: dict[str, str] = {
    "company": "单位名称", "person": "人名", "contact": "联系方式", "code": "证件 / 账号编号",
    "performance": "带名称的业绩 / 荣誉", "property": "文档属性", "other": "其它身份线索",
}

#: 段落所在故事 → 定位标签的前缀（正文 P12、文本框 B3-2、页眉 H1-1、页脚 F2-1、脚注 N1-1、尾注 E1-1；文档属性 A-作者名）
_STORY_PREFIX: dict[str, str] = {"main": "P", "textbox": "B", "header": "H", "footer": "F", "footnote": "N", "endnote": "E"}
_STORY_NAMES: dict[str, str] = {"header": "页眉", "footer": "页脚", "textbox": "文本框", "footnote": "脚注", "endnote": "尾注"}


@dataclass(frozen=True)
class Unit:
    """交给模型的一段材料：一个段落，或一项有值的文档属性。

    ``text`` 是给模型看的文字（记号字符换成空格、压掉连续空白）；``raw`` 是量偏移的原文（段落的 ``text`` 或属性值）；
    ``index_map[i]`` 是 ``text`` 第 i 个字符在 ``raw`` 里的下标（两者等长）。
    """

    label: str
    text: str
    raw: str
    index_map: tuple[int, ...]
    paragraph: Optional[Paragraph] = None
    # 文档属性：(对象, 属性名, 中文名)；段落为 None
    prop: Optional[tuple[str, str, str]] = None

    @property
    def where(self) -> str:
        """给覆盖说明用的位置名。"""
        if self.prop is not None:
            return "文档属性「%s」" % self.prop[2]
        return "「%s」" % self.label


def collapse(text: str) -> tuple[str, tuple[int, ...]]:
    """压掉连续空白（含记号字符换成的空格）：返回 (压缩后的文字, 每个字符在原文里的下标)。"""
    pieces: list[str] = []
    index_map: list[int] = []
    pending_space = False
    for index, ch in enumerate(text):
        if ch.isspace():
            pending_space = bool(pieces)
            continue
        if pending_space:
            pieces.append(" ")
            index_map.append(index - 1)
            pending_space = False
        pieces.append(ch)
        index_map.append(index)
    return "".join(pieces), tuple(index_map)


def _unit_label(paragraph: Paragraph) -> str:
    prefix = _STORY_PREFIX.get(paragraph.story, paragraph.story)
    if paragraph.story == MAIN_STORY:
        return "P%d" % (paragraph.index or 0)
    if paragraph.story == "textbox":
        return "B%d-%d" % (paragraph.textbox_id or 0, paragraph.index_in_story)
    name = story_name(paragraph.story, paragraph.part or "", 1)  # header-1 / footer-2
    digits = "".join(ch for ch in name.rsplit("-", 1)[-1] if ch.isdigit()) or "1"
    return "%s%s-%d" % (prefix, digits, paragraph.index_in_story)


def _property_units(document: DocxDocument) -> list[Unit]:
    units: list[Unit] = []
    for owner, name, label in PROPERTY_FIELDS:
        value = getattr(getattr(document, owner, None), name, None)
        if value is None or not str(value).strip():
            continue
        units.append(_string_unit("A-%s" % name, str(value).strip(), (owner, name, label)))
    for number, prop in enumerate(document.custom_properties, start=1):
        if prop.value is None or not str(prop.value).strip() or _is_software_property(prop.name):
            continue
        units.append(_string_unit("A-custom-%d" % number, str(prop.value).strip(), ("custom_properties", prop.name, "自定义属性「%s」" % prop.name)))
    return units


def _is_software_property(name: Any) -> bool:
    """编写软件自己写进自定义属性的内部字段（WPS 的 KSOProductBuildVer、KSOTemplateDocerSaveRecord、ICV：
    版本号、保存记录、文档标识），不是作者留下的信息，不交给模型。"""
    text = str(name or "").strip()
    return text.upper().startswith("KSO") or text.upper() == "ICV"


def _string_unit(label: str, value: str, prop: tuple[str, str, str]) -> Unit:
    text, index_map = collapse(value)
    return Unit(label=label, text=text, raw=value, index_map=index_map, prop=prop)


def collect_units(document: DocxDocument, *, with_properties: bool = True) -> list[Unit]:
    """取出全部材料：文档属性 → 文本框 → 页眉页脚 → 脚注尾注 → 正文段落（都在 :data:`IDENTITY_STORIES` 里，没有文字的段落不要）。

    正文排在最后：超过研判上限时看不到的是正文尾部，覆盖说明能写清楚是哪一段之后。
    """
    units: list[Unit] = _property_units(document) if with_properties else []
    others: list[Paragraph] = []
    main: list[Paragraph] = []
    for paragraph in document.iter_paragraphs(IDENTITY_STORIES):
        if not paragraph.text.strip():
            continue
        (others if paragraph.story != MAIN_STORY else main).append(paragraph)
    for paragraph in others + main:
        raw = "".join(" " if ch in MARKER_CHARS else ch for ch in paragraph.text)
        text, index_map = collapse(raw)
        if not text.strip():
            continue  # 只有图形占位、记号的段落没有可看的文字
        units.append(Unit(_unit_label(paragraph), text, raw, index_map, paragraph=paragraph))
    return units


#: 模型抄写定位标签时的常见写法：``P5`` / ``[P5]`` / ``第 5 段`` / ``B1-2`` / ``H1-1#2``；文档属性是 ``A-creator`` / ``A-custom-2``
_LABEL_RE = re.compile(r"([A-Z])[ \t]*(\d+)[ \t]*(?:[-－—–][ \t]*(\d+))?", re.IGNORECASE)
_PROPERTY_LABEL_RE = re.compile(r"A-(custom-\d+|[A-Za-z_]+)", re.IGNORECASE)
#: 摘录 / 暗号两侧可能被模型加上的引号、括号、省略号
_QUOTE_CHARS = "「」『』“”\"'‘’《》〈〉()（）[]【】… \t"
#: 摘录至少要有这么多个字才算核对过（太短的话在段落里随便就能对上）
MIN_EXCERPT_CHARS = 4


def _normalize_label(label: str) -> str:
    """把模型给的定位标签归一成单元标签的写法；认不出返回空串。"""
    text = label.strip()
    property_label = _PROPERTY_LABEL_RE.search(text)
    if property_label:
        return "A-%s" % property_label.group(1).lower()
    match = _LABEL_RE.search(text)
    if match:
        return "%s%s%s" % (match.group(1).upper(), match.group(2), "-%s" % match.group(3) if match.group(3) else "")
    if text.strip(_QUOTE_CHARS + "第段行").isdigit():
        return "P%s" % text.strip(_QUOTE_CHARS + "第段行")
    return ""


def unit_at(units: list[Unit], label: Any) -> Optional[Unit]:
    """按模型给的定位标签找材料（容忍方括号、「第 N 段」这类写法；续段回到整段）。"""
    if not isinstance(label, str):
        return None
    wanted = _normalize_label(label)
    return next((unit for unit in units if unit.label == wanted), None) if wanted else None


# ---------------------------------------------------------------------------
# 分块
# ---------------------------------------------------------------------------

#: 续段从这里写的切分点往前找句读，尽量不把一句话拦腰切断
_CUT_AFTER = "。；！？!?"


@dataclass(frozen=True)
class Piece:
    """装进块里的一个片段：一个材料单元，或超长单元的一段（``part`` 是续段序号，整段时为 None）。"""

    unit: Unit
    text: str
    part: Optional[int] = None


def _split_long(text: str, limit: int) -> list[str]:
    """超长的一段文字按 ``limit`` 切成几段，优先在句读后切。"""
    pieces: list[str] = []
    start = 0
    while len(text) - start > limit:
        window = text[start : start + limit]
        cut = max(window.rfind(mark) for mark in _CUT_AFTER)
        if cut < limit // 2:
            cut = limit - 1
        pieces.append(text[start : start + cut + 1])
        start += cut + 1
    pieces.append(text[start:])
    return pieces


def make_chunks(units: list[Unit], *, chars: Optional[int] = None, max_chunks: Optional[int] = None) -> list[list[Piece]]:
    """把材料装成块：每块不超过 ``chars`` 个字符（算上定位标签），至多 ``max_chunks`` 块（默认取模块常量）。

    装不进去的单元不装（调用方按「没看」处理，写进覆盖说明——不静默截断）。
    """
    chars = CHUNK_CHARS if chars is None else chars
    max_chunks = MAX_CHUNKS if max_chunks is None else max_chunks
    chunks: list[list[Piece]] = []
    current: list[Piece] = []
    used = 0
    for unit in units:
        room = chars - len(unit.label) - 6
        parts = _split_long(unit.text, room) if len(unit.text) > room else [unit.text]
        for number, text in enumerate(parts, start=1):
            cost = len(unit.label) + len(text) + 6
            if current and used + cost > chars:
                if len(chunks) == max_chunks:
                    return chunks
                chunks.append(current)
                current, used = [], 0
            current.append(Piece(unit, text, number if len(parts) > 1 else None))
            used += cost
    if current:
        if len(chunks) == max_chunks:
            return chunks
        chunks.append(current)
    return chunks


def _piece_label(piece: Piece) -> str:
    """块里一行的定位标签：整段是单元自己的标签，续段加 ``#序号``（核对时都回到同一个单元）。"""
    return piece.unit.label if piece.part is None else "%s#%d" % (piece.unit.label, piece.part)


def plan_chunks(units: list[Unit]) -> tuple[list[list[Piece]], list[Unit]]:
    """装块并算出哪些单元没装进去（超过上限）：返回 ``(块, 没看的单元)``。续段只装进去一部分的单元也算没看。"""
    chunks = make_chunks(units)
    covered: dict[str, set] = {}
    for chunk in chunks:
        for piece in chunk:
            covered.setdefault(piece.unit.label, set()).add(piece.part)
    unseen = [unit for unit in units if len(covered.get(unit.label, ())) != _part_count(unit)]
    return chunks, unseen


def _part_count(unit: Unit) -> int:
    """一个单元按默认块大小会被拆成几段。"""
    room = CHUNK_CHARS - len(unit.label) - 6
    return len(_split_long(unit.text, room)) if len(unit.text) > room else 1


def _chunk_text(chunk: list[Piece], *, suffix_of=None) -> list[str]:
    """一块里的行：``[标签] 文字``；``suffix_of(unit)`` 有返回值时接在行尾（暗号候选清单）。"""
    lines: list[str] = []
    for piece in chunk:
        line = "[%s] %s" % (_piece_label(piece), piece.text)
        extra = suffix_of(piece.unit) if suffix_of is not None else None
        if extra:
            line += " ｜候选：%s" % "、".join(extra)
        lines.append(line)
    return lines


# ---------------------------------------------------------------------------
# 模型调用：限流 → 关闭思考的单次调用 → 记用量；取消信号可与调用竞速
# ---------------------------------------------------------------------------


async def call_identity_model(messages: list[dict[str, str]]) -> str:
    """一次模型研判（做法与方案解析的 ``call_parse_model`` 相同）：过集群 TPM 限流 → 关闭思考的单次结构化调用 →
    按现有方式记用量（归属取当前用量上下文；没有上下文——脚本 / 单测——不记）。

    失败（超时、限流等不到、模型报错）一律抛异常，由检查函数落「模型研判未完成」；重试沿用客户端已有的重试。
    """
    return (await call_model_once(messages)).content


@dataclass(frozen=True)
class ModelReply:
    """一次模型调用的结果：正文与 token 用量（用量供冒烟脚本统计；正式流程的用量另由 ``record_llm_usage`` 落库）。"""

    content: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    latency_ms: int = 0


#: 模型客户端按事件循环缓存：一个任务几十块复用一个连接池；Celery 每个任务各有一个事件循环，循环结束客户端随之回收
_model_clients: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _model_client() -> Any:
    """当前事件循环上的模型客户端（关闭思考；没有就建一个）。"""
    loop = asyncio.get_running_loop()
    client = _model_clients.get(loop)
    if client is None:
        from backend.services.llm_factory import create_llm_client

        client = create_llm_client(timeout=MODEL_CALL_TIMEOUT_SECONDS, thinking=False)
        _model_clients[loop] = client
    return client


async def call_model_once(messages: list[dict[str, str]], *, rate_limit: bool = True, record_usage: bool = True) -> ModelReply:
    """发一次请求：``rate_limit`` 过集群 TPM 限流，``record_usage`` 按现有方式记用量——冒烟脚本把这两个关掉
    （本机不碰共享的 Redis 与用量表）；检查函数走的 :func:`call_identity_model` 两个都开着。"""
    from backend.services.usage_recorder import record_llm_usage

    client = _model_client()
    started = time.monotonic()

    def record(status: str, response: Any = None, error: Optional[str] = None) -> None:
        if not record_usage:
            return
        try:
            record_llm_usage(
                response=response,
                latency_ms=int((time.monotonic() - started) * 1000),
                status=status,
                error_message=(error or "")[:500] or None,
                extra_raw_usage={"_scene": USAGE_SCENE},
            )
        except Exception:  # noqa: BLE001 — 计量失败不影响研判
            pass

    def limited() -> Any:
        from backend.services.llm_rate_limiter import acquire_llm_rate_limit, estimate_tokens_from_messages

        return acquire_llm_rate_limit(timeout=RATE_LIMIT_WAIT_SECONDS, estimated_tokens=estimate_tokens_from_messages(messages))

    class _NoLimit:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_exc: Any) -> None:
            return None

    try:
        async with limited() if rate_limit else _NoLimit():
            response = await asyncio.wait_for(client.generate(messages=_to_messages(messages)), timeout=MODEL_CALL_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        record("timeout", error="blind check identity check timed out")
        raise
    except Exception as exc:  # noqa: BLE001 — 原样抛给检查函数
        record("error", error=str(exc))
        raise
    record("success", response)
    content = getattr(response, "content", None)
    usage = getattr(response, "usage", None)
    details = getattr(usage, "prompt_tokens_details", None) if usage is not None else None
    cached = getattr(details, "cached_tokens", None) if details is not None else None
    return ModelReply(
        content=content if isinstance(content, str) else "",
        prompt_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
        completion_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
        total_tokens=int(getattr(usage, "total_tokens", 0) or 0),
        cached_tokens=int(cached or 0),
        latency_ms=int((time.monotonic() - started) * 1000),
    )


def _to_messages(messages: list[dict[str, str]]) -> list[Any]:
    """内部消息（dict）→ Mini-Agent 的 ``Message``。"""
    from backend.utils.mini_agent_utils import setup_mini_agent_path

    setup_mini_agent_path()
    from mini_agent.schema import Message

    return [Message(role=message["role"], content=message["content"]) for message in messages]


class ModelCallFailed(Exception):
    """这一块没能得到模型的结论：调用出错，或返回的内容无法解析。"""


async def _ask_model(messages: list[dict[str, str]], cancel_event: Optional[asyncio.Event]) -> str:
    """调一次模型；执行中被取消时抛 ``runner.SchemeCheckCancelled``（调用期间也看取消信号）。"""
    from backend.services.blind_check_engine.runner import SchemeCheckCancelled

    call = asyncio.ensure_future(call_identity_model(messages))
    if cancel_event is None:
        return await call
    waiter = asyncio.ensure_future(cancel_event.wait())
    try:
        done, _pending = await asyncio.wait({call, waiter}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        if not waiter.done():
            waiter.cancel()
    if call not in done:
        call.cancel()
        try:
            await call
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 — 撤回这次调用，结果不再使用
            pass
        raise SchemeCheckCancelled()
    if call.cancelled():
        raise ModelCallFailed("模型调用被取消")
    return call.result()


def _raise_if_cancelled(cancel_event: Optional[asyncio.Event]) -> None:
    from backend.services.blind_check_engine.runner import SchemeCheckCancelled

    if cancel_event is not None and cancel_event.is_set():
        raise SchemeCheckCancelled()


def _parse_json_object(content: str) -> Optional[dict[str, Any]]:
    """从模型输出里取第一个 JSON 对象（容忍 Markdown 代码块与前后说明文字）；取不到返回 None。"""
    text = content.strip()
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        ch = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    data = json.loads(text[start : index + 1])
                except ValueError:
                    return None
                return data if isinstance(data, dict) else None
    return None


# ---------------------------------------------------------------------------
# 规则：引用要求的句式、联系方式、暗号候选
# ---------------------------------------------------------------------------

#: 句读边界（取命中所在的句子）
_SENTENCE_END = "。；！？!?\r\n\x0c\x0e"
#: 「不得 / 禁止 / 不允许……出现」这类引用要求的句式：否定词 + 至多 6 个汉字 + 可选动词 + 可选引号 /「如」，
#: 后面紧跟命中——命中的是在陈述要求，不是泄露
_NEGATION_RE = re.compile(
    r"(?:不得|禁止|不允许|不应|不能|严禁|请勿|勿|不)[\u4e00-\u9fff]{0,6}"
    r"(?:出现|含有|包含|使用|写|填写|署名|泄露|透露|带有|含|载明|注明|标注|标识|显示)?"
    r"[「『“\"‘'(（]?\s*(?:如|例如|包括)?\s*[「『“\"‘'(（]?\s*$"
)


def in_negation_context(text: str, start: int) -> bool:
    """``text[start:]`` 处的命中是不是落在「不得出现……」这类引用要求的句子里（否定词后面紧跟命中）。"""
    begin = max(text.rfind(mark, 0, start) for mark in _SENTENCE_END) + 1
    return _NEGATION_RE.search(text[begin:start]) is not None


#: 规则直接认定的联系方式：手机号（前后不能紧挨数字 / 字母，避免从身份证号这类更长的编号里截出来）、邮箱
_MOBILE_RE = re.compile(r"(?<![\dA-Za-z])1[3-9]\d{9}(?![\dA-Za-z])")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")


def contact_hits(text: str) -> list[tuple[int, int, str]]:
    """文字里规则能认定的联系方式：``[(起点, 终点, 名称)]``（区间按 ``text`` 的下标，半开）。"""
    hits = [(match.start(), match.end(), "手机号") for match in _MOBILE_RE.finditer(text)]
    hits += [(match.start(), match.end(), "邮箱") for match in _EMAIL_RE.finditer(text)]
    return sorted(hits)


#: 暗号候选：汉字之间（可隔空格）夹带的英文字母串或单个符号
_CANDIDATE_RE = re.compile(r"(?<=[\u4e00-\u9fff])[ ]*(?P<run>[A-Za-z]+|[^\w\s])[ ]*(?=[\u4e00-\u9fff])")


def is_cipher_symbol(ch: str) -> bool:
    """一个字符能不能当「夹在汉字之间的图形符号」候选：非 ASCII、不是文字、不是标点（常用标点在汉字之间是正常写法）。"""
    return ord(ch) >= 0x80 and not ch.isalnum() and unicodedata.category(ch)[0] != "P"


def cipher_candidates(text: str) -> list[tuple[int, int, str]]:
    """一段文字里的暗号候选：``[(起点, 终点, 字母串或符号)]``（区间按 ``text`` 的下标，半开）。"""
    found: list[tuple[int, int, str]] = []
    for match in _CANDIDATE_RE.finditer(text):
        run = match.group("run")
        if not ((run.isascii() and run.isalpha()) or is_cipher_symbol(run)):
            continue
        found.append((match.start("run"), match.end("run"), run))
    return found


# ---------------------------------------------------------------------------
# 回到原文核对
# ---------------------------------------------------------------------------


#: 线索类型的中文名 → 类型代码（模型把 type 写成中文时也能对上）
_CLUE_TYPE_BY_LABEL: dict[str, str] = {label: key for key, label in CLUE_TYPES.items()}


def clue_type_of(value: Any) -> str:
    """模型给的 ``type`` → 类型代码（英文代码或中文名都认；不认识的按「其它身份线索」）。"""
    if isinstance(value, str):
        key = value.strip().lower()
        if key in CLUE_TYPES:
            return key
        return _CLUE_TYPE_BY_LABEL.get(value.strip(), "other")
    return "other"


def clean_excerpt(value: Any) -> str:
    """模型给的摘录：去掉两侧的引号、括号与省略号，压掉连续空白。"""
    if not isinstance(value, str):
        return ""
    return collapse(value.strip().strip(_QUOTE_CHARS))[0]


def locate_excerpt(unit: Unit, excerpt: Any) -> Optional[tuple[int, int, int, int]]:
    """模型给的摘录在该单元的文字里逐字找得到才算：返回 ``(文字里的起点, 终点, 原文里的起点, 原文里的终点)``。

    比较前两边都压掉连续空白（模型可能改写空格 / 换行）；这样还找不到时再去掉全部空白比一次
    （模型把汉字之间的空格抄丢了也算）；摘录里用省略号把前后两处连在一起时，取其中找得到的那一段。找不到返回 None。
    """
    wanted = clean_excerpt(excerpt)
    if not wanted:
        return None
    if wanted == unit.text:
        found = (0, len(unit.text) - 1)  # 整个单元就这么几个字（如文档属性「作者：张三」）：不用再核
    else:
        if len(wanted) < MIN_EXCERPT_CHARS:
            return None  # 太短的摘录（两三个字）在段落里随便就能对上，起不到核对作用
        found = _find_in(unit, wanted)
    if found is None and ("…" in wanted or "..." in wanted):
        # 摘录用省略号把前后两处连在一起：取其中找得到的（最长的）那一段
        for part in sorted((clean_excerpt(part) for part in re.split(r"…+|\.{3,}", wanted)), key=len, reverse=True):
            if len(part) < 4:
                break
            found = _find_in(unit, part)
            if found is not None:
                wanted = part
                break
    if found is None:
        return None
    position, last = found
    return position, last + 1, unit.index_map[position], unit.index_map[last] + 1


def _find_in(unit: Unit, wanted: str) -> Optional[tuple[int, int]]:
    """``wanted`` 在单元文字里的 ``(起点, 终点)``（都按下标，终点含）：先按压过空白的文字找，找不到再去掉全部空白找。"""
    position = unit.text.find(wanted)
    if position >= 0:
        return position, position + len(wanted) - 1
    bare_wanted = "".join(wanted.split())
    bare_position = "".join(unit.text.split()).find(bare_wanted) if bare_wanted else -1
    if bare_position < 0:
        return None
    keep = [index for index, ch in enumerate(unit.text) if not ch.isspace()]
    return keep[bare_position], keep[bare_position + len(bare_wanted) - 1]


def _near_first(chunk_units: list[Unit], label: Any) -> tuple[Optional[Unit], list[Unit]]:
    """模型说的那一行，以及这一块里其它行（离那一行近的在前）；标签认不出时只有按顺序排列的全部行。"""
    unit = unit_at(chunk_units, label)
    if unit is None:
        return None, list(chunk_units)
    center = chunk_units.index(unit)
    return unit, sorted((other for other in chunk_units if other is not unit), key=lambda other: abs(chunk_units.index(other) - center))


def locate_in_chunk(chunk_units: list[Unit], label: Any, excerpt: Any) -> tuple[Optional[Unit], Optional[tuple[int, int, int, int]], bool]:
    """在一块里给模型给的线索找位置：先看它说的那一行；那一行对不上（表格里串了一行、标签抄错）时，按离得最近的先后
    在这一块的其它行里找同样的文字。返回 ``(单元, 位置, 是不是改到了别的行)``；都找不到返回 ``(None, None, False)``。"""
    unit, others = _near_first(chunk_units, label)
    if unit is not None:
        located = locate_excerpt(unit, excerpt)
        if located is not None:
            return unit, located, False
    wanted = clean_excerpt(excerpt)
    if len(wanted) < MIN_EXCERPT_CHARS:
        return None, None, False  # 两三个字的摘录挪到别的行去对上，说明不了什么
    for other in others:
        located = locate_excerpt(other, excerpt)
        if located is not None:
            return other, located, True
    return None, None, False


def cipher_in_chunk(
    chunk_units: list[Unit], label: Any, text: str, candidates: dict[str, list[tuple[int, int, str]]]
) -> tuple[Optional[Unit], list[tuple[int, int, str]], bool]:
    """同 :func:`locate_in_chunk`，找的是「这一行的候选里有模型说的那个」；候选写法不分大小写。"""
    unit, others = _near_first(chunk_units, label)
    wanted = text.casefold()

    def matching(other: Unit) -> list[tuple[int, int, str]]:
        return [position for position in candidates[other.label] if position[2].casefold() == wanted]

    if unit is not None:
        found = matching(unit)
        if found:
            return unit, found, False
    for other in others:
        found = matching(other)
        if found:
            return other, found, True
    return None, [], False


def _window(text: str, start: int, end: int, *, before: int = 40, after: int = 80) -> str:
    """违规记录的原文摘录：以线索为中心取一段窗口，被截掉的两端加省略号。"""
    left = max(0, start - before)
    right = min(len(text), end + after)
    return "%s%s%s" % ("…" if left else "", text[left:right], "…" if right < len(text) else "")


# ---------------------------------------------------------------------------
# 违规记录
# ---------------------------------------------------------------------------


def _header_sections(document: DocxDocument) -> dict[tuple[str, str], list[int]]:
    """(故事种类, 部件名) → 引用它的节序号（0 起）。"""
    uses, _unused = effective_parts(document)
    return {(use.kind, use.part.part): sorted(set(use.sections)) for use in uses}


def unit_violation(
    part_sections: dict[tuple[str, str], list[int]],
    unit: Unit,
    *,
    excerpt: str,
    char_start: Optional[int],
    char_end: Optional[int],
    actual_value: Any,
    actual_display: str,
    detail: str,
) -> Violation:
    """指向一个材料单元的违规记录：正文段落按段序号；文本框 / 页眉页脚 / 脚注尾注用 ``story`` + 位置标签；
    文档属性是文档级记录（``story="document"``，``location_label`` 写明是哪一项属性）。"""
    fields = dict(
        excerpt=clip(excerpt, EXCERPT_MAX_CHARS),
        actual_value=actual_value,
        actual_display=clip(actual_display, DISPLAY_MAX_CHARS),
        detail=clip(detail, DETAIL_MAX_CHARS),
    )
    if unit.prop is not None:
        return document_violation("文档属性 · %s" % unit.prop[2], **fields)
    paragraph = unit.paragraph
    assert paragraph is not None
    fields.update(char_start=char_start, char_end=char_end)
    if paragraph.story == MAIN_STORY:
        return Violation(
            paragraph_index=paragraph.index, story=MAIN_STORY, section_index=paragraph.section_index,
            location_label=location_of(paragraph), **fields,
        )
    if paragraph.story == "textbox":
        return Violation(
            story=story_name("textbox", "", paragraph.textbox_id or 0),
            location_label=clip("第 %d 个文本框 · 第 %d 段" % (paragraph.textbox_id or 0, paragraph.index_in_story), LOCATION_MAX_CHARS),
            **fields,
        )
    sections = part_sections.get((paragraph.story, paragraph.part or ""), ())
    indexes = sorted(set(sections))
    label = "%s · 第 %d 段" % (_STORY_NAMES.get(paragraph.story, paragraph.story), paragraph.index_in_story)
    if indexes:
        label += "（第 %s 节）" % "、".join(str(value + 1) for value in indexes)
    return Violation(
        story=story_name(paragraph.story, paragraph.part or "", 1),
        section_index=indexes[0],
        location_label=clip(label, LOCATION_MAX_CHARS),
        **fields,
    )


#: 违规记录的先后：正文段落按段序号，其后文本框、页眉页脚等其它故事，文档属性放最后
_STORY_ORDER: dict[str, int] = {MAIN_STORY: 0, "textbox": 1, "header": 2, "footer": 3, "footnote": 4, "endnote": 5}


def _unit_order(unit: Unit) -> tuple[int, int]:
    if unit.prop is not None:
        return (9, 0)
    paragraph = unit.paragraph
    assert paragraph is not None
    return (_STORY_ORDER.get(paragraph.story, 6), paragraph.index if paragraph.index is not None else paragraph.index_in_story)


def _where_of(unit: Unit) -> str:
    """覆盖说明里的位置名：正文「第 N 段」，其它写标签。"""
    paragraph = unit.paragraph
    if paragraph is not None and paragraph.story == MAIN_STORY and paragraph.index is not None:
        return "正文第 %d 段" % paragraph.index
    return unit.where


# ---------------------------------------------------------------------------
# 提示词
# ---------------------------------------------------------------------------

#: JSON 输出格式的通用要求
_JSON_RULE = "只输出一个 JSON 对象，不要任何解释，不要 Markdown 代码块。"

_IDENTITY_SYSTEM = """你是暗标（匿名评标）评审助手。暗标要求投标文件中不得出现任何能识别投标人身份的信息。
你会收到一份投标文件里的文字：每行开头方括号里是位置标签（P 开头是正文段落，B 是文本框，H 是页眉，F 是页脚，N、E 是脚注尾注，A 开头是文档属性即文件元数据），后面是这一处的原文。
任务：逐行阅读，找出暴露【投标人】身份的线索。只依据给出的文字判断，不要臆测。
算身份线索的：
1. 投标人（供应商、承包人、服务商）的公司全称、简称、字号、曾用名，以及其分公司、子公司的名称；
2. 人名：法定代表人、项目负责人、技术负责人、联系人、编制人等，包括「张工」「李经理」这类带姓的称呼；
3. 联系方式：电话、手机、传真、邮箱、网址、QQ / 微信号、地址、邮编；
4. 能关联到具体单位的编号：统一社会信用代码、税号、资质证书编号、安全生产许可证编号、开户行与银行账号、业绩合同编号、人员证书编号等；
5. 带具体名称的自身业绩、荣誉、认证、专利（如「我公司承建的×××工程」「我公司荣获×××奖」）；
6. 文档属性（A 开头的行）里是具体人名、单位名、电脑账号名的值。
不算身份线索的，不要报：
- 招标人、招标代理机构、监督部门、交易中心、评标专家、设计单位、监理单位等项目参与方的名称和联系方式，它们不是投标人的身份；
- 引用招标文件要求或法律法规的句子，例如「不得出现投标人名称」「以投标人名称命名」「加盖单位公章」「投标人应具备……」，这是在陈述要求，不是泄露；
- 没有具体名称的泛指：「投标人」「供应商」「承包人」「中标人」「我公司」「本公司」「本单位」；
- 标准、规范、图集、认证体系的名称和编号（如 GB 50300、ISO 9001），以及设备材料的品牌、制造商、型号（如「采用西门子 PLC」），除非文字说明投标人就是该厂商或其代理商；
- 日期、金额、工期、比例等与身份无关的数字，以及「×××」「XXX」这类占位符。
文档属性里的 Administrator、user、WPS Office、Microsoft Office 这类通用名称也不算。
输出格式：%s
{"clues": [{"loc": "这一行的位置标签，即方括号里的字母和数字，例如 P12、B3-2、H1-1、A-creator", "excerpt": "原文里连续的一小段，逐字复制，不要改动文字和标点，不要用省略号连接两处；要包含线索本身，10 到 60 个字", "type": "company、person、contact、code、performance、property、other 之一", "reason": "一句话说明它为什么暴露投标人身份，40 字以内"}]}
没有发现任何线索时输出 {"clues": []}。同一行里有多处线索时分别列出。""" % _JSON_RULE

_CIPHER_SYSTEM = """你是暗标（匿名评标）评审助手。有的投标人会在投标文件的汉字之间穿插无意义的英文字母或图形符号作为暗号（例如「交ABB接」「太行★区」「质量☆保证」），以便评标时被认出来。暗标评审要求查出这类暗号。
你会收到文档中「汉字之间夹带英文字母或图形符号」的位置：每行是一处原文，开头方括号里是位置标签，行末列出这一行里需要你判断的候选。
算暗号：候选的字母串或符号在上下文里没有含义，不是术语、缩写、单位、型号，也不是正常的符号用法，像是故意插进去的记号；或者同一个无意义的字母串、符号在文中反复出现。
不算暗号：专业术语和缩写（BIM、EPC、GPS、LED、PLC、CPR 等）、单位和量符号、型号代号、有实际含义的符号（如用「★」标注重点或表示星级、用「→」表示流程方向、用「※」表示注释）。
只依据给出的文字判断；拿不准时不要报。
输出格式：%s
{"marks": [{"loc": "这一行的位置标签，即方括号里的字母和数字，例如 P12、B3-2", "text": "判定为暗号的候选，照抄行末「候选」里的写法，不要加引号", "reason": "一句话说明为什么像暗号，40 字以内"}]}
没有暗号时输出 {"marks": []}。""" % _JSON_RULE


def _messages(system: str, user: str) -> list[dict[str, str]]:
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _chunk_user(title: str, chunk: list[Piece], number: int, total: int, lines: list[str], tail: str = "") -> str:
    return "检查项：%s。\n下面是文档文字的第 %d/%d 块，共 %d 行，每行开头方括号里是位置标签：\n%s%s\n请按系统说明输出 JSON。" % (
        title, number, total, len(lines), "\n".join(lines), tail,
    )


def identity_messages(chunk: list[Piece], number: int, total: int) -> list[dict[str, str]]:
    """身份线索一块的消息。"""
    tail = "\n其中 A 开头的行是文档属性（文件元数据），不是正文。" if any(piece.unit.prop for piece in chunk) else ""
    user = _chunk_user("不允许出现投标人名称（人员、联系方式等身份线索一并查）", chunk, number, total, _chunk_text(chunk), tail)
    return _messages(_IDENTITY_SYSTEM, user)


def cipher_messages(chunk: list[Piece], number: int, total: int, candidates: dict[str, list[tuple[int, int, str]]]) -> list[dict[str, str]]:
    """暗号一块的消息：行末带这一行的候选。"""
    lines = _chunk_text(chunk, suffix_of=lambda unit: [run for _start, _end, run in candidates[unit.label]])
    return _messages(_CIPHER_SYSTEM, _chunk_user("不允许汉字间夹带字母 / 符号暗号", chunk, number, total, lines))


# ---------------------------------------------------------------------------
# 逐块调模型
# ---------------------------------------------------------------------------

_SECRET_LIKE_RE = re.compile(r"[A-Za-z0-9_\-]{24,}")


def _brief_error(exc: BaseException) -> str:
    """研判未完成的原因（写进覆盖说明）：异常类型加说明的前 120 个字；长的字母数字串（可能是密钥）打码。"""
    name = type(exc).__name__
    if isinstance(exc, asyncio.TimeoutError):
        return "调用超时（%d 秒内没有返回）" % int(MODEL_CALL_TIMEOUT_SECONDS)
    if name == "LLMRateLimitError":
        return "排队等待模型限流超时"
    return _SECRET_LIKE_RE.sub("…", "%s：%s" % (name, exc))[:160]


def _progress(context: Any, item_key: str, **data: Any) -> None:
    """模型研判的进度（``phase=model_checking``，带已处理 / 总块数）；没有进度回调时不发。"""
    publish = getattr(context, "publish", None)
    if publish is not None:
        publish("status", {"status": "running", "phase": "model_checking", "group_key": "content", "item_key": item_key, **data})


async def _judge_in_chunks(
    chunks: list[list[Piece]],
    *,
    item_key: str,
    context: Any,
    messages_of: Any,
    accept: Any,
) -> tuple[list[tuple[int, list[Unit], str]], int]:
    """逐块交模型。``messages_of(块号)`` 给出这一块的消息；``accept(解析结果, 这一块的单元)`` 收下模型给的条目并返回
    ``(丢弃数, 改到别的行的条数)``。

    返回 ``(研判未完成的块 [(块号, 涉及的单元, 原因)], 丢弃的条目总数, 改到别的行的条数, 因时间预算用完没看的单元)``：
    调用失败或返回无法解析的块都算未完成，不在这里重试（重试沿用模型客户端已有的）。一个检查项的模型研判总用时超过
    :data:`MODEL_ITEM_TIME_BUDGET_SECONDS` 后，剩下的块不再交给模型（由调用方写进覆盖说明）。执行中被取消抛
    ``runner.SchemeCheckCancelled``。
    """
    from backend.services.blind_check_engine.runner import SchemeCheckCancelled

    total = len(chunks)
    started = time.monotonic()
    failed: list[tuple[int, list[Unit], str]] = []
    unjudged: list[Unit] = []  # 时间预算用完后没再交给模型的块
    dropped = 0
    relocated = 0
    for number, chunk in enumerate(chunks, start=1):
        _raise_if_cancelled(getattr(context, "cancel_event", None))
        units = list(dict.fromkeys(piece.unit for piece in chunk))
        if number > 1 and time.monotonic() - started > MODEL_ITEM_TIME_BUDGET_SECONDS:
            unjudged.extend(units)
            continue
        _progress(context, item_key, checked_chunks=number - 1, total_chunks=total)
        try:
            data = _parse_json_object(await _ask_model(messages_of(number), getattr(context, "cancel_event", None)))
            if data is None:
                raise ModelCallFailed("模型返回的内容无法解析")
            misplaced, moved = accept(data, units)
            dropped += misplaced
            relocated += moved
        except Exception as exc:  # noqa: BLE001 — 取消原样抛出，其余都记成这一块未完成
            if isinstance(exc, SchemeCheckCancelled):
                raise
            failed.append((number, units, str(exc) if isinstance(exc, ModelCallFailed) else _brief_error(exc)))
        _progress(context, item_key, checked_chunks=number, total_chunks=total)
    _raise_if_cancelled(getattr(context, "cancel_event", None))
    return failed, dropped, relocated, unjudged


def _switch(value: Any, what: str) -> Optional[CheckResult]:
    """开关要求的校验：机器值是 ``True`` 才检查；其它写法落「暂不支持」（开关为「否」由 runner 记未检查）。"""
    if value is True:
        return None
    return CheckResult(unsupported="%s要求的机器值应为开关（是 / 否），暂不支持这种要求写法" % what)


def _assemble(
    document: DocxDocument,
    units: list[Unit],
    found: dict[str, list[dict[str, Any]]],
    failed: list[tuple[int, list[Unit], str]],
    unseen: list[Unit],
    unjudged: list[Unit],
    dropped: int,
    relocated: int = 0,
    *,
    what: str,
    method: str,
    total_chunks: int,
    record_of: Any,
    summary: str,
    extra_notes: list[str],
) -> CheckResult:
    """把模型给的条目折算成结论（两个模型检查项共用）：违规记录按文档顺序；没得到结论的位置计入 ``undetermined``。"""
    index = {unit.label: unit for unit in units}
    part_sections = _header_sections(document)
    violations = [
        record_of(part_sections, index[label], items)
        for label in sorted(found, key=lambda label: _unit_order(index[label]))
        for items in (found[label],)
        if items
    ]
    pending = [
        unit for unit in dict.fromkeys([u for _number, us, _reason in failed for u in us] + list(unseen) + list(unjudged))
        if not found.get(unit.label)
    ]
    notes = [method] if method else []
    if dropped:
        notes.append("模型给出的 %d 处%s在原文里找不到对应文字，已丢弃" % (dropped, what))
    if relocated:
        notes.append("模型给出的 %d 处%s标错了行，已按原文改到同一块里找得到的位置" % (relocated, what))
    for number, us, reason in failed:
        notes.append("第 %d 块（共 %d 块）模型研判未完成（%s），涉及 %d 个位置，需人工确认" % (number, total_chunks, reason, len(us)))
    if unseen:
        notes.append(
            "文档共 %d 个有文字的位置，超过单次研判上限（%d 块）；从%s起的 %d 个位置没有交给模型，需人工确认"
            % (len(units), MAX_CHUNKS, _where_of(unseen[0]), len(unseen))
        )
    if unjudged:
        notes.append(
            "模型研判用时超过 %d 秒的预算；从%s起的 %d 个位置没有交给模型，需人工确认"
            % (int(MODEL_ITEM_TIME_BUDGET_SECONDS), _where_of(unjudged[0]), len(unjudged))
        )
    notes.extend(extra_notes)
    return CheckResult(
        violations=tuple(violations), actual_summary=summary, notes=tuple(notes),
        undetermined=len(pending), undetermined_what="个位置（模型研判未完成）",
    )


# ---------------------------------------------------------------------------
# 不允许出现投标人名称
# ---------------------------------------------------------------------------


def _add_rule_contacts(units: list[Unit], clues: dict[str, list[dict[str, Any]]]) -> int:
    """手机号、邮箱按规则直接算「联系方式」线索，不依赖模型（模型已报了同一处的不重复记）。

    落在「不得出现……」这类引用要求的句子里的不计，返回这部分的数量。
    """
    negated = 0
    for unit in units:
        if unit.prop is not None:
            continue
        for start, end, name in contact_hits(unit.text):
            own = clues.get(unit.label, ())
            if any(start < item["end"] and item["start"] < end for item in own):
                continue
            if in_negation_context(unit.text, start):
                negated += 1
                continue
            clues.setdefault(unit.label, []).append({
                "type": "contact", "type_label": name, "excerpt": unit.text[start:end], "start": start, "end": end,
                "reason": "文档里出现了%s，可联系到具体的人或单位" % name, "source": "rule",
            })
    return negated


def _identity_record(part_sections: dict, unit: Unit, items: list[dict[str, Any]]) -> Violation:
    start = min(item["start"] for item in items)
    end = max(item["end"] for item in items)
    listing = "、".join(
        "「%s」（%s%s）" % (clip(item["excerpt"], 40), item["type_label"], "：%s" % item["reason"] if item["reason"] else "")
        for item in items
    )
    return unit_violation(
        part_sections, unit,
        excerpt=_window(unit.text, start, end),
        char_start=unit.index_map[start], char_end=unit.index_map[end - 1] + 1,
        actual_value=[
            {
                "type": item["type"], "type_label": item["type_label"], "excerpt": item["excerpt"],
                "char_start": unit.index_map[item["start"]], "char_end": unit.index_map[item["end"] - 1] + 1,
                "reason": item["reason"], "source": item["source"],
            }
            for item in items
        ],
        actual_display="、".join("%s×%d" % pair for pair in Counter(item["type_label"] for item in items).most_common()),
        detail="要求不允许出现投标人名称；%s有 %d 处身份线索：%s" % ("这里" if unit.prop is not None else "本段", len(items), listing),
    )


async def check_no_bidder_name(
    document: DocxDocument, _results: ClassificationResults, value: Any, context: Any = None
) -> CheckResult:
    """不允许出现投标人名称：正文、表格内文字、文本框、页眉页脚、脚注尾注和文档属性里的身份线索
    （单位名称 / 简称、人名、联系方式、可关联到单位的编号、带名称的业绩荣誉）由模型逐块研判，每处线索回到原文核对。

    每个段落（每项文档属性）一条记录，``actual_value`` 逐处列出线索、类型、理由与来源（模型 / 规则）。
    模型研判未完成的块、超过上限没看的位置计入 ``undetermined``：没有查出线索时转需人工确认，不判通过。
    """
    unsupported = _switch(value, "投标人名称")
    if unsupported is not None:
        return unsupported
    units = collect_units(document)
    if not units:
        return CheckResult(not_applicable_note="文档里没有文字，文档属性里也没有带值的项，没有可检查的对象")
    clues: dict[str, list[dict[str, Any]]] = {}

    def accept(data: dict[str, Any], chunk_units: list[Unit]) -> tuple[int, int]:
        entries = data.get("clues")
        if not isinstance(entries, list):
            raise ModelCallFailed("模型返回的内容不是要求的结构")
        dropped = 0
        relocated = 0
        for entry in entries:
            unit, located, moved = (
                locate_in_chunk(chunk_units, entry.get("loc"), entry.get("excerpt")) if isinstance(entry, dict) else (None, None, False)
            )
            relocated += int(moved)
            if unit is None or located is None:
                dropped += 1
                continue
            start, end = located[0], located[1]
            kind = clue_type_of(entry.get("type"))
            own = clues.setdefault(unit.label, [])
            same = [item for item in own if item["type"] == kind and item["start"] < end and start < item["end"]]
            if same:
                # 同一类线索在同一处报了两次（摘录长短不同）：留范围大的那条
                if not any(start < item["start"] or end > item["end"] for item in same):
                    continue
                clues[unit.label] = own = [item for item in own if item not in same]
            reason = str(entry.get("reason") or "").strip()
            own.append({
                "type": kind, "type_label": CLUE_TYPES[kind], "excerpt": unit.text[start:end], "start": start, "end": end,
                "reason": clip(reason, 120), "source": "model",
            })
        return dropped, relocated

    chunks, unseen = plan_chunks(units)
    failed, dropped, relocated, unjudged = await _judge_in_chunks(
        chunks, item_key="no_bidder_name", context=context,
        messages_of=lambda number: identity_messages(chunks[number - 1], number, len(chunks)), accept=accept,
    )
    negated = _add_rule_contacts(units, clues)
    kinds = Counter(item["type_label"] for items in clues.values() for item in items)
    if kinds:
        summary = "发现 %d 处身份线索：%s" % (sum(kinds.values()), "、".join("%s×%d" % pair for pair in kinds.most_common()))
    else:
        summary = "没有发现投标人名称、人员、联系方式等身份线索"
    if failed or unseen or unjudged:
        summary += "；另有一部分位置模型研判未完成"
    extra = []
    if negated:
        extra.append("另有 %d 处手机号 / 邮箱落在引用要求的句子里，未计" % negated)
    return _assemble(
        document, units, clues, failed, unseen, unjudged, dropped, relocated,
        what="线索", record_of=_identity_record, summary=summary, extra_notes=extra, total_chunks=len(chunks),
        method="身份线索由模型分 %d 块逐块研判；手机号、邮箱另按规则识别" % len(chunks),
    )


# ---------------------------------------------------------------------------
# 不允许汉字间夹带字母 / 符号暗号
# ---------------------------------------------------------------------------


def _cipher_record(part_sections: dict, unit: Unit, items: list[dict[str, Any]]) -> Violation:
    positions = [position for item in items for position in item["positions"]]
    start = min(position[0] for position in positions)
    end = max(position[1] for position in positions)
    listing = "、".join("「%s」%s" % (item["text"], "（%s）" % item["reason"] if item["reason"] else "") for item in items)
    return unit_violation(
        part_sections, unit,
        excerpt=_window(unit.text, start, end),
        char_start=unit.index_map[start], char_end=unit.index_map[end - 1] + 1,
        actual_value=[
            {
                "text": item["text"], "count": len(item["positions"]), "reason": item["reason"], "source": "model",
                "spans": [[unit.index_map[a], unit.index_map[b - 1] + 1] for a, b, _run in item["positions"]],
            }
            for item in items
        ],
        actual_display="、".join("%s%s" % (item["text"], "×%d" % len(item["positions"]) if len(item["positions"]) > 1 else "") for item in items),
        detail="要求不允许汉字间夹带字母 / 符号暗号；本段有 %d 处疑似暗号：%s" % (len(positions), listing),
    )


async def check_no_cipher_mark(
    document: DocxDocument, _results: ClassificationResults, value: Any, context: Any = None
) -> CheckResult:
    """不允许汉字间夹带字母 / 符号暗号：先按规则取候选（汉字之间夹带的英文字母串或图形符号），含候选的段落交模型
    逐处研判是不是暗号；模型给的暗号必须是该段的候选之一才采信。每个段落一条记录。

    没有候选时不调模型（直接通过）。模型研判未完成的块、超过上限没看的段落计入 ``undetermined``。
    """
    unsupported = _switch(value, "汉字间夹带字母 / 符号暗号")
    if unsupported is not None:
        return unsupported
    units = collect_units(document, with_properties=False)
    candidates = {unit.label: cipher_candidates(unit.text) for unit in units}
    targets = [unit for unit in units if candidates[unit.label]]
    method = "先按规则找出汉字之间（可隔空格）夹带英文字母或图形符号的位置，再由模型逐处研判；字母加数字的组合（如 GB50300）不算"
    if not targets:
        return CheckResult(actual_summary="汉字之间没有夹带英文字母或图形符号的位置", notes=(method,))
    marks: dict[str, list[dict[str, Any]]] = {}

    def accept(data: dict[str, Any], chunk_units: list[Unit]) -> tuple[int, int]:
        entries = data.get("marks")
        if not isinstance(entries, list):
            raise ModelCallFailed("模型返回的内容不是要求的结构")
        dropped = 0
        relocated = 0
        for entry in entries:
            text = clean_excerpt(entry.get("text")) if isinstance(entry, dict) else ""
            unit, found, moved = (
                cipher_in_chunk(chunk_units, entry.get("loc"), text, candidates) if text else (None, [], False)
            )
            relocated += int(moved)
            if unit is None or not found:
                dropped += 1
                continue
            own = marks.setdefault(unit.label, [])
            if any(item["text"].casefold() == found[0][2].casefold() for item in own):
                continue
            own.append({
                "text": found[0][2], "positions": found, "reason": clip(str(entry.get("reason") or "").strip(), 120),
            })
        return dropped, relocated

    chunks, unseen = plan_chunks(targets)
    failed, dropped, relocated, unjudged = await _judge_in_chunks(
        chunks, item_key="no_cipher_mark", context=context,
        messages_of=lambda number: cipher_messages(chunks[number - 1], number, len(chunks), candidates), accept=accept,
    )
    count = sum(len(item["positions"]) for items in marks.values() for item in items)
    if count:
        summary = "发现 %d 处疑似暗号（%s），涉及 %d 个段落" % (
            count, "、".join(sorted({item["text"] for items in marks.values() for item in items})), len(marks))
    else:
        summary = "汉字之间夹带英文字母或图形符号的位置共 %d 处，经模型研判没有暗号" % sum(len(candidates[u.label]) for u in targets)
    if failed or unseen or unjudged:
        summary += "；另有一部分位置模型研判未完成"
    return _assemble(
        document, units, marks, failed, unseen, unjudged, dropped, relocated,
        what="暗号", record_of=_cipher_record, summary=summary, extra_notes=[],
        total_chunks=len(chunks),
        method="%s（%d 处候选，分 %d 块交模型研判）" % (method, sum(len(candidates[u.label]) for u in targets), len(chunks)),
    )


# ---------------------------------------------------------------------------
# 额外敏感关键词（确定性匹配，不调模型）
# ---------------------------------------------------------------------------

_KEYWORD_SEPARATORS = re.compile(r"[、,，;；\n]+")


def extra_keywords_of(value: Any) -> Optional[list[str]]:
    """额外敏感关键词的机器值：规范化后是字符串列表；也接受写成一条字符串（按顿号、逗号、分号、换行拆）。其它写法不支持。"""
    if isinstance(value, str):
        parts: list[Any] = _KEYWORD_SEPARATORS.split(value)
    elif isinstance(value, (list, tuple, set)):
        parts = list(value)
    else:
        return None
    return [keyword for keyword in dict.fromkeys(str(part).strip() for part in parts) if keyword]


def _keyword_record(part_sections: dict, unit: Unit, items: list[dict[str, Any]]) -> Violation:
    start = min(item["start"] for item in items)
    end = max(item["end"] for item in items)
    counter = Counter(item["keyword"] for item in items)
    return unit_violation(
        part_sections, unit,
        excerpt=_window(unit.text, start, end),
        char_start=unit.index_map[start], char_end=unit.index_map[end - 1] + 1,
        actual_value=[
            {"keyword": item["keyword"], "char_start": unit.index_map[item["start"]], "char_end": unit.index_map[item["end"] - 1] + 1}
            for item in items
        ],
        actual_display="、".join("「%s」×%d" % pair for pair in counter.most_common()),
        detail="要求不得出现额外敏感关键词；%s命中 %d 处：%s" % (
            "这里" if unit.prop is not None else "本段", len(items), "、".join("「%s」×%d" % pair for pair in counter.most_common())),
    )


def check_extra_keywords(document: DocxDocument, _results: ClassificationResults, value: Any) -> CheckResult:
    """额外敏感关键词：用户给的每个词在文档文字（正文、表格内文字、文本框、页眉页脚、脚注尾注）和文档属性里逐个找，
    命中即违规，不需要模型；每处命中给出段落位置与字符范围，一个段落一条记录。

    命中落在「不得出现……」这类引用要求的句子里的不计（否定词后面紧跟关键词），数量写进覆盖说明。
    没有设置关键词时落「不适用」。
    """
    keywords = extra_keywords_of(value)
    if keywords is None:
        return CheckResult(unsupported="额外敏感关键词要求的机器值应是关键词列表，暂不支持这种要求写法")
    if not keywords:
        return CheckResult(not_applicable_note="没有设置额外敏感关键词，没有可检查的对象")
    units = collect_units(document)
    if not units:
        return CheckResult(not_applicable_note="文档里没有文字，文档属性里也没有带值的项，没有可检查的对象")
    # 长的词在前：同一位置有多个词能对上时取最长的那个
    pattern = re.compile("|".join(re.escape(keyword) for keyword in sorted(keywords, key=len, reverse=True)), re.IGNORECASE)
    hits: dict[str, list[dict[str, Any]]] = {}
    negated = 0
    for unit in units:
        for match in pattern.finditer(unit.text):
            if unit.prop is None and in_negation_context(unit.text, match.start()):
                negated += 1
                continue
            hits.setdefault(unit.label, []).append({"keyword": match.group(0), "start": match.start(), "end": match.end()})
    counter = Counter(item["keyword"] for items in hits.values() for item in items)
    if counter:
        summary = "命中 %d 处：%s" % (sum(counter.values()), "、".join("「%s」×%d" % pair for pair in counter.most_common()))
    else:
        summary = "没有出现设置的 %d 个关键词" % len(keywords)
    extra: list[str] = []
    if negated:
        extra.append("另有 %d 处命中落在「不得出现……」这类引用要求的句子里，未计" % negated)
    return _assemble(
        document, units, hits, [], [], [], 0, what="命中", total_chunks=0, record_of=_keyword_record, summary=summary,
        extra_notes=extra, method="关键词按文字逐个匹配，不区分英文字母的大小写",
    )


#: 本模块的 3 个检查函数
ALL_CHECKS: tuple[Any, ...] = (check_no_bidder_name, check_no_cipher_mark, check_extra_keywords)



__all__ = [
    "ALL_CHECKS", "CHUNK_CHARS", "CLUE_TYPES", "IDENTITY_STORIES", "MAX_CHUNKS", "MODEL_CALL_TIMEOUT_SECONDS",
    "MODEL_ITEM_TIME_BUDGET_SECONDS", "MIN_EXCERPT_CHARS", "PROPERTY_FIELDS", "RATE_LIMIT_WAIT_SECONDS", "USAGE_SCENE",
    "ModelReply", "Unit",
    "call_identity_model", "call_model_once", "check_extra_keywords", "check_no_bidder_name", "check_no_cipher_mark",
    "cipher_candidates", "collapse", "collect_units", "contact_hits", "extra_keywords_of", "in_negation_context",
    "locate_excerpt", "make_chunks", "unit_violation",
]
