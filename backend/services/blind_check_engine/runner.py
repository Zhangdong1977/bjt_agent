"""检查引擎的逐项判定与入口（任务 07）。

- :func:`evaluate_item` 判一个检查项：停用 / 未设置 / 未实现 / 降级 / 调检查函数，产出 :class:`ItemOutcome`。
  纯函数（只读文档模型与归类结果），单测与冒烟脚本直接调。
- :func:`evaluate_document` 按方案快照逐项判（同步版，给冒烟脚本与单测用）。
- :func:`summarize` 出计数（``task.summary`` 与报告接口同一个口径）。
- :func:`run_scheme_check` 是 Celery 任务调用的异步入口：加载文档 → 归类 → 逐项判定（发进度、看取消）→
  一个事务落库 → 写 ``task.summary``。文档打不开抛 :class:`SchemeCheckError`（可读文案）。
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from pydantic import ValidationError
from sqlalchemy import select

from backend.models import Document
from backend.schemas.blind_check_scheme import SchemeSnapshot
from backend.services.blind_check_docx.classify import checks_available, classify_document
from backend.services.blind_check_docx.errors import DocxLoadError
from backend.services.blind_check_docx.loader import load_docx
from backend.services.blind_check_docx.model import DocxDocument

from backend.services.blind_check_engine.persistence import persist_outcomes
from backend.services.blind_check_engine.registry import CHECKS, FALSE_IS_REQUIREMENT, affecting_warnings
from backend.services.blind_check_engine.scope import HEADING, body_classes, heading_classes, in_scope
from backend.services.blind_check_engine.types import (
    COVERAGE_NOTE_MAX_CHARS,
    FAILED,
    NOT_SUPPORTED,
    SKIPPED,
    EvaluatedItem,
    clip,
    finalize,
    item_field,
    needs_confirmation,
    not_supported,
    skipped,
    summarize,  # noqa: F401  (re-export：调用方从 runner 取)
    summarize_counts,  # noqa: F401
)


class SchemeCheckError(Exception):
    """检查没能执行：文档打不开 / 不是 docx / 待检文档不在了。``message`` 是给用户看的中文说明。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class SchemeCheckCancelled(Exception):
    """执行中被要求中止（用户取消或页面关闭）：不落任何结果，由调用方走现有的取消路径。"""


def _item_name(item: Any) -> str:
    group_label = item_field(item, "group_label") or ""
    label = item_field(item, "label") or item_field(item, "item_key") or ""
    return "%s·%s" % (group_label, label) if group_label else label


def resolve_inherited_value(item: Any, items: Iterable[Any]) -> tuple[Any, str]:
    """「同正文 / 继承通用设置」的取值，按同一方案里被继承的那一项解析（任务 15，2026-12-18）。

    规范化后这类项的机器值为空、只有 ``inherit_from = [分组, 检测项]``。返回 ``(用于判定的机器值, 说明)``：
    被继承的项找不到、已停用、或自己也没有取值时机器值为 ``None``，说明里写明缺哪一项。只解析一层，不追继承链。
    """
    inherit_from = item_field(item, "inherit_from")
    if not inherit_from or not isinstance(inherit_from, (list, tuple)) or len(inherit_from) < 2:
        return None, ""
    group_key = item_field(item, "group_key")
    target = (str(inherit_from[0]), str(inherit_from[1]))
    retargeted = ""
    if group_key == "heading" and _SUB_LEVEL_ITEM_RE.match(str(item_field(item, "item_key") or "")):
        # 「二级及以下标题按正文口径检测」开启时，二至七级标题的分级项写「继承通用设置」是按正文那一项
        suffix = target[1]
        if target == ("heading", suffix) and suffix in _SUB_LEVEL_BODY_TARGETS and _sub_levels_follow_body(items):
            target = _SUB_LEVEL_BODY_TARGETS[suffix]
            retargeted = "（二级及以下标题按正文口径）"
    for other in items:
        if (item_field(other, "group_key"), item_field(other, "item_key")) != target:
            continue
        if item_field(other, "enabled", True) is False:
            return None, "被继承的「%s」已停用%s" % (_item_name(other) or target[1], retargeted)
        value = item_field(other, "value")
        empty = value is None or (isinstance(value, str) and not value.strip()) or (isinstance(value, (list, dict)) and not value)
        if empty:
            return None, "被继承的「%s」自己也没有取值%s" % (_item_name(other) or target[1], retargeted)
        return value, "取值按「%s」%s" % (_item_name(other) or target[1], retargeted)
    return None, "方案里没有「%s」这一项%s" % (target[1], retargeted)


#: 二至七级标题的分级项：``lv2_size`` … ``lv7_indent_chars``
_SUB_LEVEL_ITEM_RE = re.compile(r"^lv[2-7]_")
#: 这些分级项写「继承通用设置」、且「二级及以下标题按正文口径检测」开启时，改按正文对应项。
#: 缩进不在此列：标题的「缩进」是整段缩进，正文只有「首行缩进」，不是同一个属性（与取值规范化 blind_check_values.INHERIT_TARGETS 一致）
_SUB_LEVEL_BODY_TARGETS = {
    "size_half_points": ("body", "size_half_points"),
    "font_names": ("body", "font_names"),
    "align": ("body", "align"),
}


def _sub_levels_follow_body(items: Iterable[Any]) -> bool:
    """方案里「二级及以下标题按正文口径检测」是否启用且为「是」。"""
    for other in items:
        if (item_field(other, "group_key"), item_field(other, "item_key")) == ("heading", "sub_levels_follow_body"):
            return item_field(other, "enabled", True) is not False and item_field(other, "value") is True
    return False


#: 标题的「通用格式」项：判定对象是标题段落的字体 / 字号 / 对齐 / 缩进 / 行距 / 字形。「二级及以下标题按正文口径检测」
#: 开启时，这些项只管一级标题（二级及以下由分级项和正文口径去判）。级别类、编号类、识别方式的开关项不在此列——
#: 它们本来就要看全部标题
_HEADING_FORMAT_KEYS: frozenset[str] = frozenset(
    {
        "font_names", "size_half_points", "align", "indent_chars", "line_spacing_pt",
        "font_extra", "no_bold", "must_bold", "no_italic", "no_underline", "no_color", "standard_black",
        "no_shading", "no_emphasis", "no_strike", "no_border", "char_spacing", "no_custom_char_spacing",
        "char_scale", "west_font_names", "check_west_font", "no_spaces",
    }
)


class _HeadingsUpToLevelOne:
    """归类结果的只读视图：标题段落只保留一级的，其余原样。``scope.heading_classes`` 经 ``results.main`` 取段落，
    所以把 ``main`` 里二级及以下的标题滤掉，标题通用格式项就只判一级标题。"""

    def __init__(self, results: Any) -> None:
        self._results = results
        self.main = tuple(
            item for item in results.main
            if not (item.category == HEADING and in_scope(item) and (item.level or 0) > 1)
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._results, name)


def _scoped_results(item: Any, items: Iterable[Any], results: Any) -> tuple[Any, str]:
    """按方案里的开关收窄检查函数看到的结果；返回 (给检查函数用的结果, 要写进覆盖说明的一句)。"""
    if (
        item_field(item, "group_key") == "heading"
        and item_field(item, "item_key") in _HEADING_FORMAT_KEYS
        and _sub_levels_follow_body(items)
    ):
        return _HeadingsUpToLevelOne(results), "「二级及以下标题按正文口径检测」已开启：本项只检查一级标题"
    return results, ""


def _preflight(
    document: DocxDocument, results: Any, item: Any, items: Iterable[Any]
) -> tuple[Optional[EvaluatedItem], Optional["CheckSpec"], Any, str]:
    """``evaluate_item`` 的前置检查（口径见 ``evaluate_item``）。

    返回 ``(提前得出的结论, 登记项, 用于判定的机器值, 继承说明)``：前四步有任何一步得出结论时第一项不是 ``None``；
    走到「可以调检查函数」时第一项是 ``None``，后三项有用。
    """
    name = _item_name(item)
    group_key = item_field(item, "group_key")
    item_key = item_field(item, "item_key")
    if item_field(item, "enabled", True) is False:
        return EvaluatedItem(item, skipped("检查项已停用，未检查")), None, None, ""
    if not str(item_field(item, "raw") or "").strip():
        return EvaluatedItem(item, skipped("要求未设置，未检查")), None, None, ""
    spec = CHECKS.get((group_key, item_key))
    if spec is None:
        return EvaluatedItem(item, not_supported("检查引擎尚未实现「%s」，未检查" % name)), None, None, ""
    value = item_field(item, "value")
    inherited_note = ""
    if value is None and item_field(item, "inherit_from"):
        value, inherited_note = resolve_inherited_value(item, items)
        if value is None:
            return (
                EvaluatedItem(
                    item,
                    needs_confirmation(
                        "「%s」写的是%s，但%s；未检查，需人工确认"
                        % (name, item_field(item, "display") or "继承其它项的取值", inherited_note),
                        summary="未检查",
                    ),
                ),
                None,
                None,
                "",
            )
    if value is None:
        return (
            EvaluatedItem(item, skipped("要求未设置（%s），未检查" % (item_field(item, "display") or "空"))),
            None,
            None,
            "",
        )
    # False 一般是「开关为否」；三态项（registry.FALSE_IS_REQUIREMENT）的 False 是一条要求（「不得……」），照常往下判
    if value is False and (group_key, item_key) not in FALSE_IS_REQUIREMENT:
        return EvaluatedItem(item, skipped("开关为「否」，本项不检查")), None, None, ""

    if spec.category is not None:
        note = checks_available(spec.category, document, results)
        if note is not None:
            return (
                EvaluatedItem(
                    item, needs_confirmation("%s；「%s」未检查，需人工确认" % (note, name), summary="未检查")
                ),
                None,
                None,
                "",
            )
    return None, spec, value, inherited_note


def _conclude(
    item: Any,
    spec: "CheckSpec",
    result: CheckResult,
    *,
    inherited_note: str = "",
    warnings: Iterable[str] = (),
) -> EvaluatedItem:
    """把检查函数的输出折算成结论，并补上继承取值与文档模型不完整之处的说明。"""
    name = _item_name(item)
    affecting = affecting_warnings(spec, list(warnings))
    if result.unsupported is None and result.not_applicable_note is None and not result.violations:
        if affecting:
            return EvaluatedItem(
                item,
                needs_confirmation(
                    "文档模型有不完整之处（%s）；「%s」没有查出违规，但需人工确认" % ("；".join(affecting), name),
                    summary=result.actual_summary,
                ),
            )
    outcome = finalize(result)
    if inherited_note and outcome.status not in (NOT_SUPPORTED, SKIPPED):
        # 取值来自别的检查项：写进覆盖说明，让用户知道这一项是按谁的取值判的
        outcome = replace(
            outcome,
            coverage_note=clip(
                "；".join(part for part in (inherited_note, outcome.coverage_note) if part), COVERAGE_NOTE_MAX_CHARS
            ),
        )
    if affecting and outcome.status == FAILED:
        # 不通过照常；但模型有不完整之处，可能还有没查出来的——写进覆盖说明
        outcome = replace(
            outcome,
            coverage_note=clip(
                "；".join(part for part in (outcome.coverage_note, "文档模型有不完整之处（%s），可能还有没查出来的" % "；".join(affecting)) if part),
                COVERAGE_NOTE_MAX_CHARS,
            ),
        )
    return EvaluatedItem(item, outcome)


def evaluate_item(
    document: DocxDocument,
    results: Any,
    item: Any,
    *,
    warnings: Iterable[str] = (),
    items: Iterable[Any] = (),
) -> EvaluatedItem:
    """判一个检查项（口径见模块与 types 的说明；顺序即优先级）。

    停用 → 未设置（raw 为空 / 机器值为空且不是继承 / 开关为否）→ 未实现（不在登记表）→ 要求写法不支持 →
    归类不可靠（``checks_available`` 有说明：空文档、归不出正文、全文没有可靠标题……一律「需人工确认」，
    哪怕文档里一个字都没有也不记「不适用」）→ 调检查函数 → 文档模型有不完整之处。

    ``items`` 是同一方案里的全部检查项：机器值为空但标了「同正文 / 继承通用设置」的项，按
    ``resolve_inherited_value`` 取被继承项的取值再判；解析不出来落「需人工确认」。拿不到同一方案的检查项时这类项也落「需人工确认」。

    只调同步的检查函数；需要模型研判的检查项（登记了 ``model_func``）走 :func:`evaluate_model_item`。
    """
    early, spec, value, inherited_note = _preflight(document, results, item, items)
    if early is not None:
        return early
    assert spec is not None
    scoped, scope_note = _scoped_results(item, items, results)
    return _conclude(
        item,
        spec,
        spec.func(document, scoped, value),
        inherited_note="；".join(part for part in (inherited_note, scope_note) if part),
        warnings=warnings,
    )


@dataclass(frozen=True)
class ModelContext:
    """给模型检查函数的上下文：取消信号、同一方案的全部检查项、任务 id（记用量用）、进度回调。

    ``publish(event_type, data)`` 与 :func:`run_scheme_check` 的 ``publish`` 是同一个：模型检查耗时长，可以发
    ``status``（``status=running``、``phase=model_checking``、带已处理 / 总块数）让页面显示进度；``None`` 时不发。
    """

    cancel_event: Optional[asyncio.Event] = None
    items: tuple[Any, ...] = ()
    task_id: Optional[str] = None
    publish: Optional[Callable[[str, dict[str, Any]], None]] = None


async def evaluate_model_item(
    document: DocxDocument,
    results: Any,
    item: Any,
    *,
    warnings: Iterable[str] = (),
    items: Iterable[Any] = (),
    cancel_event: Optional[asyncio.Event] = None,
    task_id: Optional[str] = None,
    publish: Optional[Callable[[str, dict[str, Any]], None]] = None,
) -> EvaluatedItem:
    """与 :func:`evaluate_item` 同一套前置检查，但检查函数是协程（``CheckSpec.model_func``）。

    没登记 ``model_func`` 的项退回同步函数。模型检查函数拿到的要求值同样是解析过继承的；执行中任务被取消时抛
    :class:`SchemeCheckCancelled`（由检查函数自己定期看 ``context.cancel_event``，或由调用方在前后检查）。
    """
    early, spec, value, inherited_note = _preflight(document, results, item, items)
    if early is not None:
        return early
    assert spec is not None
    if spec.model_func is None:
        scoped, scope_note = _scoped_results(item, items, results)
        return _conclude(
            item,
            spec,
            spec.func(document, scoped, value),
            inherited_note="；".join(part for part in (inherited_note, scope_note) if part),
            warnings=warnings,
        )
    context = ModelContext(
        cancel_event=cancel_event, items=tuple(items), task_id=task_id, publish=publish
    )
    scoped, scope_note = _scoped_results(item, items, results)
    result = await spec.model_func(document, scoped, value, context)
    return _conclude(
        item,
        spec,
        result,
        inherited_note="；".join(part for part in (inherited_note, scope_note) if part),
        warnings=warnings,
    )


def evaluate_document(
    document: DocxDocument,
    items: Iterable[Any],
    *,
    cancel_event: Optional[asyncio.Event] = None,
    on_progress: Optional[Callable[[int, int, EvaluatedItem], None]] = None,
) -> list[EvaluatedItem]:
    """同步版：归类一次，逐项判。检查项之间看 ``cancel_event``，已置位抛 :class:`SchemeCheckCancelled`。"""
    results = classify_document(document)
    sequence = list(items)
    total = len(sequence)
    evaluated: list[EvaluatedItem] = []
    for index, item in enumerate(sequence, start=1):
        if cancel_event is not None and cancel_event.is_set():
            raise SchemeCheckCancelled()
        one = evaluate_item(document, results, item, warnings=document.warnings, items=sequence)
        evaluated.append(one)
        if on_progress is not None:
            on_progress(index, total, one)
    return evaluated


# ---------------------------------------------------------------------------
# 异步入口（Celery 任务调用）
# ---------------------------------------------------------------------------


def _check_cancel(cancel_event: Optional[asyncio.Event]) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise SchemeCheckCancelled()


async def _yield_to_loop() -> None:
    """让出事件循环两拍：取消监听（每秒查一次中止信号）有机会把 ``cancel_event`` 置位。

    逐项判定是同步计算，只有检查项之间会让出；监听协程的定时器若在我们的同步计算期间到期，
    它的回调排在我们的恢复之后——连续让两拍才能保证它先跑。
    """
    await asyncio.sleep(0)
    await asyncio.sleep(0)


def snapshot_of(task: Any) -> SchemeSnapshot:
    """任务上的方案快照；读不出来抛可读错误。"""
    raw = getattr(task, "scheme_snapshot", None)
    if not isinstance(raw, dict):
        raise SchemeCheckError("任务没有检查方案快照，本次检查未执行；请重新发起检查")
    try:
        return SchemeSnapshot.model_validate(raw)
    except ValidationError as exc:
        raise SchemeCheckError("任务的检查方案快照读不出来，本次检查未执行；请重新发起检查") from exc


async def task_document_path(db: Any, task: Any) -> str:
    """待检文档的文件路径（读完后提交，把连接还回池里，检查期间不占着事务）。文档不在了抛可读错误。"""
    document_id = getattr(task, "document_id", None)
    if not document_id:
        raise SchemeCheckError("任务没有关联待检文档，本次检查未执行；请重新上传后再发起检查")
    row = (await db.execute(select(Document).where(Document.id == str(document_id)))).scalar_one_or_none()
    await db.commit()
    path = str(getattr(row, "file_path", "") or "")
    if row is None or not path or not Path(path).is_file():
        raise SchemeCheckError("待检文档文件已不存在，本次检查未执行；请重新上传后再发起检查")
    return path


async def run_scheme_check(
    task: Any,
    db: Any,
    *,
    cancel_event: Optional[asyncio.Event] = None,
    publish: Optional[Callable[[str, dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    """方案化流程的一次检查：加载文档 → 归类 → 按方案快照逐项判定 → 落库。

    调用方（Celery 任务）在同一会话里持有已认领（``running``）的任务行；这里用同一个 ``db`` 读写，
    结果一个事务提交。确定性检查项不调模型、不调 OCR；登记了 ``model_func`` 的检查项（语义类）会调模型，
    用量靠调用方设置的用量上下文记在任务名下——方案里只有确定性项时任务名下零用量，结算沿现有路径（结算为 0）。

    进度事件走调用方给的 ``publish(event_type, data)``，事件名与旧流程一致：``status``（running + phase）。

    - ``phase=engine_started``：开始读文档
    - ``phase=document_loaded``：文档读好了（``paragraph_count`` / ``section_count``）
    - ``phase=classified``：段落归类完成（``body_paragraphs`` / ``heading_paragraphs``：可判的正文、标题段数）
    - ``phase=item_checked``：判完一项（``checked_count`` / ``total``、这一项的 key、名称、结论、违规数）

    完成后的 ``result`` 与 ``status=completed`` 由调用方（Celery 分支）发，与旧流程收尾一致。

    返回 ``{"status": "completed", "summary", "violation_count", "elapsed_seconds"}``；执行期间任务被取消
    （接口已落库）时返回 ``{"status": "cancelled"}``，不写任何结果。
    抛 ``SchemeCheckError``（文档打不开 / 待检文档不在了，文案可直接给用户）、``SchemeCheckCancelled``。
    """
    emit = publish or (lambda _event_type, _data: None)
    started = time.perf_counter()
    snapshot = snapshot_of(task)
    path = await task_document_path(db, task)
    _check_cancel(cancel_event)
    emit("status", {"status": "running", "phase": "engine_started"})
    try:
        document = await asyncio.to_thread(load_docx, path)
    except DocxLoadError as exc:
        raise SchemeCheckError(exc.message) from exc
    _check_cancel(cancel_event)
    emit(
        "status",
        {
            "status": "running",
            "phase": "document_loaded",
            "paragraph_count": len(document.paragraphs),
            "section_count": len(document.sections),
        },
    )
    results = await asyncio.to_thread(classify_document, document)
    _check_cancel(cancel_event)
    emit(
        "status",
        {
            "status": "running",
            "phase": "classified",
            "body_paragraphs": len(body_classes(results)),
            "heading_paragraphs": len(heading_classes(results)),
        },
    )
    total = len(snapshot.items)
    evaluated: list[EvaluatedItem] = []
    for index, item in enumerate(snapshot.items, start=1):
        _check_cancel(cancel_event)
        spec = CHECKS.get((item.group_key, item.item_key))
        if spec is not None and spec.model_func is not None:
            # 需要模型研判的项：协程路径（用量由调用方设置的用量上下文记在任务名下）
            one = await evaluate_model_item(
                document,
                results,
                item,
                warnings=document.warnings,
                items=snapshot.items,
                cancel_event=cancel_event,
                task_id=getattr(task, "id", None),
                publish=emit,
            )
        else:
            one = evaluate_item(document, results, item, warnings=document.warnings, items=snapshot.items)
        evaluated.append(one)
        emit(
            "status",
            {
                "status": "running",
                "phase": "item_checked",
                "checked_count": index,
                "total": total,
                "group_key": item.group_key,
                "item_key": item.item_key,
                "label": _item_name(item),
                "item_status": one.outcome.status,
                "violation_count": one.outcome.violation_count,
            },
        )
        await _yield_to_loop()
    _check_cancel(cancel_event)
    if not await persist_outcomes(db, task, evaluated):
        return {"status": "cancelled"}
    summary = summarize(evaluated)
    return {
        "status": "completed",
        "summary": summary,
        "violation_count": summary["total_violations"],
        "elapsed_seconds": round(time.perf_counter() - started, 3),
    }


__all__ = [
    "EvaluatedItem",
    "ModelContext",
    "SchemeCheckCancelled",
    "SchemeCheckError",
    "evaluate_document",
    "evaluate_item",
    "evaluate_model_item",
    "item_field",
    "run_scheme_check",
    "snapshot_of",
    "summarize",
    "summarize_counts",
    "task_document_path",
]
