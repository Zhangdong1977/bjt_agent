"""批注文档（任务 20，doc/workspace/49 §4.4）：生成、认领、落盘。

检查完成后给待检 docx 生成一份**带批注的副本**——每处问题一条批注、精确圈住出问题的文字，并给页面预览留了
定位书签（做法见 ``blind_check_anchors.py``）——落到 ``workspace/{user_id}/_blind_check/annotated/``，
原文件一个字节都不动。这里是接口这一层：

- **惰性生成**：用户第一次打开预览 / 下载时才生成；路径与生成时间记在任务表的两列上，之后再点直接给文件。
- **同一任务只生成一份**：行锁认领，并发点击不重复生成。
- **格式版本**：批注做法变了就换文件名（``{task_id}.v2.docx``）；任务行上记着旧格式路径的，重新生成。
- 锚点表（哪条问题标在哪）与批注文档放在一处（``{task_id}.v2.anchors.json``），两个文件都在才算「已生成」。

接口：``POST /api/blind-check/tasks/{id}/annotated-document``（生成并返回元数据 + 锚点表）、
``GET …/annotated-document``（下载；没生成过就先生成）。见 ``api/blind_check_annotate.py``。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional
from uuid import uuid4

from sqlalchemy import select, update

from backend.models import BlindCheckItemResult, BlindCheckTask, BlindCheckViolation, Document
from backend.services.blind_check_anchors import (  # noqa: F401 - 接口、测试与冒烟脚本都从这里取
    ANNOTATION_FORMAT,
    AUTHOR,
    BOOKMARK_PREFIX,
    DEFAULT_MAX_COMMENTS,
    DEFAULT_MAX_PER_ITEM,
    DOCUMENT_PREFIX,
    FAILED,
    KIND_DOCUMENT,
    KIND_FOOTER,
    KIND_HEADER,
    KIND_PARAGRAPH,
    KIND_SECTION,
    KIND_TEXT,
    MAIN_STORY,
    NEEDS_CONFIRMATION,
    NOTE_WHOLE_RUN,
    NOTE_WHOLE_UNLOCATED,
    NOTE_WHOLE_UNVERIFIED,
    PARAGRAPH_PREFIX,
    SECTION_PREFIX,
    Anchor,
    AnnotationPlan,
    AnnotateError,
    AnnotateStats,
    PlannedRecord,
    align_runs,
    build_annotated_document,
    comment_count_or_zero,
    comment_text,
    count_comments_in_file,
    iter_body_paragraphs,
    make_manifest,
    plan_annotations,
    read_annotations,
    read_bookmarks,
    visible_text_of,
    write_manifest,
)
from backend.utils.time_utils import utc_now

ANNOTATED_DIRNAME = "annotated"
DOWNLOAD_SUFFIX = ".暗标检查批注.docx"
_UNSAFE_NAME_CHARS = set('/\\:*?"<>|\x00\r\n\t')


def download_name(original_filename: str | None) -> str:
    """下载文件名：``<原名>.暗标检查批注.docx``（去掉原扩展名；原名里的路径分隔符等换成下划线）。"""
    name = "".join("_" if ch in _UNSAFE_NAME_CHARS else ch for ch in (original_filename or ""))
    if name.lower().endswith(".docx"):  # 上传件只会是 docx；别用 Path.stem（它把「..开头」的名字截成空）
        name = name[:-5]
    cleaned = name.strip(" .")
    return (cleaned[:120] or "暗标检查文档") + DOWNLOAD_SUFFIX


def annotated_target_path(workspace_path: Any, user_id: Any, task_id: str) -> Path:
    """批注件落盘位置：``workspace/{user_id}/_blind_check/annotated/{task_id}.v2.docx``（文件名带格式版本）。"""
    if not task_id or any(not (ch.isalnum() or ch in "_-") for ch in task_id):
        raise AnnotateError(500, "生成批注文档失败，请稍后重试")
    return Path(workspace_path) / str(user_id) / "_blind_check" / ANNOTATED_DIRNAME / ("%s.v%d.docx" % (task_id, ANNOTATION_FORMAT))


def manifest_path_for(document_path: Any) -> Path:
    """锚点表（JSON）与批注文档放在一处：``{task_id}.v2.anchors.json``。"""
    return Path(str(document_path)[:-len(".docx")] + ".anchors.json")


def is_current_format(path: Any) -> bool:
    """任务行上记的路径是不是现在这种格式的批注文档。旧格式的缓存要重新生成，不能当成「已归档」。"""
    return bool(path) and str(path).endswith(".v%d.docx" % ANNOTATION_FORMAT)


def _load_manifest(path: Any) -> Optional[dict]:
    """读锚点表；没有、读不了或不是现在这种格式的都按「没有」算。"""
    try:
        with open(os.fspath(path), encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, ValueError):
        return None
    return manifest if isinstance(manifest, dict) and manifest.get("format") == ANNOTATION_FORMAT else None


def _ready(path: Any) -> bool:
    """批注文档和锚点表都在，才算生成过（还原回来的旧批注件缺锚点表：重新生成，不算已归档）。"""
    return bool(path) and os.path.exists(path) and _load_manifest(manifest_path_for(path)) is not None


def _archived(path: Any, generated_at: Any) -> bool:
    """当前格式、生成过、批注文档却不在：归档下线了。"""
    return generated_at is not None and is_current_format(path) and not os.path.exists(path)


def _drop_previous(previous: Any, target: str) -> None:
    """重新生成后删掉旧格式的批注件（同一个目录里的才算；别处的不碰）。"""
    if not previous or str(previous) == target or is_current_format(previous):
        return
    old = Path(str(previous))
    if old.parent == Path(target).parent and old.is_file():
        try:
            old.unlink()
        except OSError:
            logger.warning("[blind_check_annotate] 旧批注件没删掉：%s", old.name)


logger = logging.getLogger(__name__)

#: 检查任务已成功结束的状态
COMPLETED = "completed"
_POLL_INTERVAL_SECONDS = 0.5
_ITEM_FIELDS = (
    "id", "group_key", "item_key", "group_label", "label", "raw", "expected_display", "level", "status",
    "violation_count", "coverage_note", "sort_order",
)
_RECORD_FIELDS = (
    "id", "item_result_id", "group_key", "item_key", "level", "paragraph_index", "char_start", "char_end", "story",
    "section_index", "location_label", "excerpt", "actual_value", "actual_display", "detail",
)


@dataclass(frozen=True)
class AnnotatedDocumentInfo:
    """:func:`ensure_annotated_document` 的返回：文件在哪、叫什么、多大、几条批注、锚点表。"""

    path: str
    file_name: str  #: 下载文件名「<原名>.暗标检查批注.docx」
    size_bytes: int
    comment_count: int
    cached: bool  #: True = 文件是之前生成好的（这次没有重新生成）
    generated_at: Any = None
    generation_ms: Optional[int] = None  #: 这次调用生成的才有；拿已有文件时为 None
    skipped_by_limit: int = 0  #: 因上限没加批注的（书签还在）
    unlocated_count: int = 0  #: 没能定位到文档位置的问题数
    anchors: list = field(default_factory=list)  #: 锚点表（页面预览用）
    counts: dict = field(default_factory=dict)  #: 定位情况的小计
    stats: Optional[AnnotateStats] = None  #: 这次调用生成的才有


def _row_dict(row: Any, fields: Iterable[str]) -> dict:
    return {name: getattr(row, name, None) for name in fields}


async def _load_rows(db: Any, task_id: str) -> tuple[list, list]:
    """任务的逐项结果（方案顺序）与违规记录，转成纯字典（后面在线程里用，不碰会话）。"""
    item_rows = (await db.execute(select(BlindCheckItemResult).where(BlindCheckItemResult.task_id == task_id)
                                  .order_by(BlindCheckItemResult.sort_order))).scalars().all()
    record_rows = (await db.execute(select(BlindCheckViolation).where(BlindCheckViolation.task_id == task_id))).scalars().all()
    return [_row_dict(row, _ITEM_FIELDS) for row in item_rows], [_row_dict(row, _RECORD_FIELDS) for row in record_rows]


async def _lock_task(db: Any, task_id: str) -> Any:
    """锁住任务行并重读（``FOR UPDATE`` + populate_existing）；调用方用完要 commit 或 rollback 结束事务。"""
    statement = (
        select(BlindCheckTask).where(BlindCheckTask.id == task_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    return (await db.execute(statement)).scalar_one_or_none()


async def _resolve_source(db: Any, task: Any) -> tuple[str, str]:
    """待检文档的路径与原名。文档行没了或文件没了都按「已归档下线」处理（410）。"""
    if not task.document_id:
        raise AnnotateError(410, "待检文档已不存在（可能已归档下线），无法生成批注文档")
    document = (await db.execute(select(Document).where(Document.id == str(task.document_id)))).scalar_one_or_none()
    if document is None:
        raise AnnotateError(410, "待检文档已不存在（可能已归档下线），无法生成批注文档")
    if str(document.owner_user_id) != str(task.user_id):
        raise AnnotateError(404, "待检文档不存在或无权访问")
    if not document.file_path or not os.path.exists(document.file_path):
        raise AnnotateError(410, "待检文档已不存在（可能已归档下线），无法生成批注文档")
    return str(document.file_path), str(document.original_filename or "")


async def _wait_for_file(path: str, seconds: float) -> bool:
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        if os.path.exists(path):
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)




def _build_and_place(
    source: str, temporary: str, target: str, items: list, records: list, max_per_item: int, max_comments: int
) -> AnnotateStats:
    """生成到临时文件，再原子改名到目标路径（目标路径上要么没有、要么是完整的文件）。

    锚点表先落地：两步之间被打断时目标路径上只有锚点表、没有批注文档，下一次请求不会把它当成「已生成」。
    """
    manifest = manifest_path_for(target)
    stats = build_annotated_document(
        source, temporary, items, records, max_per_item=max_per_item, max_comments=max_comments,
        manifest_path="%s.manifest" % temporary,
    )
    os.replace("%s.manifest" % temporary, manifest)
    os.replace(temporary, target)
    return stats


async def _release_claim(db: Any, task_id: str, target: str) -> None:
    """生成失败：撤回认领（路径清空），下一次点击可以立刻重试。只撤自己那次、且还没生成完的认领。"""
    try:
        row = await _lock_task(db, task_id)
        if row is not None and row.annotated_file_path == target and row.annotated_generated_at is None:
            row.annotated_file_path = None
            await db.commit()
        else:
            await db.rollback()
    except Exception:  # pragma: no cover - 撤回失败只记日志，原错误照常抛给用户
        await db.rollback()
        logger.exception("[blind_check_annotate] 撤回批注认领失败 task=%s", task_id)




def _info(
    path: str, original_name: str, *, cached: bool, generated_at: Any = None, stats: Optional[AnnotateStats] = None,
    manifest: Optional[dict] = None,
) -> AnnotatedDocumentInfo:
    manifest = manifest or {}
    counts = dict(manifest.get("counts") or {})
    return AnnotatedDocumentInfo(
        path=path, file_name=download_name(original_name), size_bytes=os.path.getsize(path),
        comment_count=stats.comment_count if stats is not None else int(manifest.get("comment_count") or counts.get("annotated") or 0),
        cached=cached, generated_at=generated_at, generation_ms=stats.generation_ms if stats is not None else None,
        skipped_by_limit=counts.get("skipped_by_limit", 0), unlocated_count=counts.get("unlocated", 0),
        anchors=list(manifest.get("anchors") or []), counts=counts, stats=stats,
    )


async def ensure_annotated_document(
    db: Any, task: Any, *, workspace_path: Any, max_per_item: int = DEFAULT_MAX_PER_ITEM,
    wait_seconds: float = 60, max_comments: int = DEFAULT_MAX_COMMENTS,
) -> AnnotatedDocumentInfo:
    """取批注文档：当前格式、文件与锚点表都在就直接给；否则生成一份——**同一任务只生成一份**。

    防止并发点击生成两份——**行锁认领、先写路径再生成**：

    1. ``SELECT … FOR UPDATE`` 锁住任务行重读两列：路径指向当前格式且文件都在 → 直接给；当前格式、生成过
       （生成时间非空）但批注文档不在 → 410（归档下线）；路径就是目标路径但生成时间为空 → 别的请求正在生成
       （或上次生成中断了）；
    2. 没人认领（路径为空，或还是旧格式的路径）：先把目标路径写进任务行并提交（认领），**生成在事务之外**做
       （CPU 活，放线程池）；
    3. 后到的请求不重复生成，等文件出现（最多 ``wait_seconds`` 秒）；等不到就认定上次没生成完，接管重新生成。
       文件先写临时文件再原子改名，所以目标路径上任何时候要么没有、要么是完整的。
    生成失败时撤回认领（路径清空），下一次点击立刻可以重试。
    """
    from fastapi.concurrency import run_in_threadpool

    task_id, target = str(task.id), str(annotated_target_path(workspace_path, task.user_id, task.id))
    if _ready(task.annotated_file_path):
        return _info(task.annotated_file_path, await _original_name(db, task), cached=True,
                     generated_at=task.annotated_generated_at, manifest=_load_manifest(manifest_path_for(task.annotated_file_path)))
    if _archived(task.annotated_file_path, task.annotated_generated_at):
        raise AnnotateError(410, "批注文档已不存在（已归档下线），无法再下载")
    items, records = await _load_rows(db, task_id)
    if not records:
        raise AnnotateError(404, "检查没有发现可批注的问题")
    if task.status != COMPLETED:
        raise AnnotateError(409, "检查还没完成，暂时不能生成批注文档")
    source, original_name = await _resolve_source(db, task)
    forced = False
    previous: Any = None
    while True:
        row = await _lock_task(db, task_id)
        if row is None:
            raise AnnotateError(404, "暗标检查任务不存在或无权访问")
        if _ready(row.annotated_file_path):
            return _info(row.annotated_file_path, original_name, cached=True, generated_at=row.annotated_generated_at,
                         manifest=_load_manifest(manifest_path_for(row.annotated_file_path)))
        if _archived(row.annotated_file_path, row.annotated_generated_at):
            raise AnnotateError(410, "批注文档已不存在（已归档下线），无法再下载")
        if row.annotated_file_path == target and not forced:
            claimed_by_other = row.annotated_file_path
            await db.rollback()  # 不改任何东西，结束事务、放掉行锁
            if await _wait_for_file(claimed_by_other, wait_seconds) and _ready(claimed_by_other):
                return _info(claimed_by_other, original_name, cached=True, manifest=_load_manifest(manifest_path_for(claimed_by_other)))
            forced = True  # 等不到：上一次认领没有生成完，接管
            continue
        previous = row.annotated_file_path
        row.annotated_file_path = target
        row.annotated_generated_at = None
        await db.commit()
        break
    temporary = "%s.tmp-%s" % (target, uuid4().hex[:8])
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        stats = await run_in_threadpool(_build_and_place, source, temporary, target, items, records, max_per_item, max_comments)
    except AnnotateError:
        await _release_claim(db, task_id, target)
        raise
    except Exception as exc:
        await _release_claim(db, task_id, target)
        logger.exception("[blind_check_annotate] 生成批注文档失败 task=%s", task_id)
        raise AnnotateError(500, "生成批注文档失败，请稍后重试") from exc
    generated_at = utc_now()
    await db.execute(
        update(BlindCheckTask).where(BlindCheckTask.id == task_id).values(annotated_generated_at=generated_at)
    )
    await db.commit()
    _drop_previous(previous, target)
    return _info(target, original_name, cached=False, generated_at=generated_at, stats=stats, manifest=stats.manifest)


async def _original_name(db: Any, task: Any) -> str:
    """已生成的批注件对应的原名；待检文档行已不在时退回任务上记的文档名。"""
    if task.document_id:
        document = (await db.execute(select(Document).where(Document.id == str(task.document_id)))).scalar_one_or_none()
        if document is not None:
            return str(document.original_filename or "")
    return str(task.document_name or "")


__all__ = [
    "ANNOTATED_DIRNAME",
    "ANNOTATION_FORMAT",
    "AUTHOR",
    "AnnotateError",
    "AnnotatedDocumentInfo",
    "AnnotationPlan",
    "AnnotateStats",
    "Anchor",
    "BOOKMARK_PREFIX",
    "COMPLETED",
    "DEFAULT_MAX_COMMENTS",
    "DEFAULT_MAX_PER_ITEM",
    "FAILED",
    "KIND_DOCUMENT",
    "KIND_FOOTER",
    "KIND_HEADER",
    "KIND_PARAGRAPH",
    "KIND_SECTION",
    "KIND_TEXT",
    "MAIN_STORY",
    "NEEDS_CONFIRMATION",
    "NOTE_WHOLE_RUN",
    "NOTE_WHOLE_UNLOCATED",
    "NOTE_WHOLE_UNVERIFIED",
    "PARAGRAPH_PREFIX",
    "SECTION_PREFIX",
    "PlannedRecord",
    "align_runs",
    "annotated_target_path",
    "build_annotated_document",
    "comment_count_or_zero",
    "comment_text",
    "count_comments_in_file",
    "download_name",
    "ensure_annotated_document",
    "is_current_format",
    "iter_body_paragraphs",
    "make_manifest",
    "manifest_path_for",
    "plan_annotations",
    "read_annotations",
    "read_bookmarks",
    "visible_text_of",
    "write_manifest",
]
