"""暗标检查的批注文档接口（任务 20）：生成、下载带批注的文档副本（每处问题一条批注，精确圈住出问题的文字）。

- ``POST /api/blind-check/tasks/{id}/annotated-document``：生成并返回元数据 + 锚点表（哪条问题标在哪、预览书签
  叫什么——页面预览用）。已生成过就直接返回已有文件的元数据。
- ``GET /api/blind-check/tasks/{id}/annotated-document``：下载；没生成过就先生成。

归属校验与报告接口同一口径（任务不存在与无权访问都回 404）。状态码：409 检查还没完成；404 没有可批注的内容；
410 原文件或批注文件已不存在（归档下线）；422 原文档读不了。生成逻辑在 ``services/blind_check_annotate.py``
（认领、落盘）与 ``services/blind_check_anchors.py``（定位、批注、锚点表）。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import FileResponse
from sqlalchemy import select

from backend.api.deps import CurrentUser, DBSession
from backend.config import get_settings
from backend.models import BlindCheckTask
from backend.schemas.blind_check_annotate import AnnotatedDocumentResponse, AnnotationAnchor
from backend.services.blind_check_annotate import AnnotateError, AnnotatedDocumentInfo, ensure_annotated_document

router = APIRouter(prefix="/blind-check", tags=["Blind Check"])


async def _owned_task(task_id: str, current_user, db: DBSession) -> BlindCheckTask:
    """当前用户的任务；不存在与无权访问同一个回答（与 ``api/blind_check.py`` 的报告接口一致）。"""
    task = (await db.execute(select(BlindCheckTask).where(BlindCheckTask.id == task_id))).scalar_one_or_none()
    if task is None or task.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="暗标检查任务不存在或无权访问")
    return task


async def _ensure(task: BlindCheckTask, db: DBSession) -> AnnotatedDocumentInfo:
    settings = get_settings()
    try:
        return await ensure_annotated_document(
            db,
            task,
            workspace_path=settings.workspace_path,
            max_per_item=getattr(settings, "blind_check_annotate_max_per_item", 0),
            max_comments=getattr(settings, "blind_check_annotate_max_comments", 3000),
            wait_seconds=settings.blind_check_annotate_wait_seconds,
        )
    except AnnotateError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


def _response(task_id: str, info: AnnotatedDocumentInfo) -> AnnotatedDocumentResponse:
    """元数据 + 锚点表。``located`` 是定位到文档位置的问题数，``annotated`` 是其中加了批注的。"""
    counts = info.counts or {}
    located = counts.get("located", len(info.anchors))
    return AnnotatedDocumentResponse(
        task_id=task_id,
        file_name=info.file_name,
        size_bytes=info.size_bytes,
        comment_count=info.comment_count,
        located_count=int(located),
        annotated_count=int(counts.get("annotated", located - info.skipped_by_limit)),
        unlocated_count=info.unlocated_count,
        skipped_by_limit=info.skipped_by_limit,
        cached=info.cached,
        generated_at=info.generated_at,
        generation_ms=info.generation_ms,
        anchors=[AnnotationAnchor.model_validate(anchor) for anchor in info.anchors],
    )


@router.post("/tasks/{task_id}/annotated-document", response_model=AnnotatedDocumentResponse)
async def create_annotated_document(
    task_id: str,
    db: DBSession,
    current_user: CurrentUser,
) -> AnnotatedDocumentResponse:
    """生成批注文档并返回元数据。同一任务只生成一份：已生成过（文件还在）就直接返回。"""
    task = await _owned_task(task_id, current_user, db)
    return _response(task_id, await _ensure(task, db))


@router.get("/tasks/{task_id}/annotated-document")
async def download_annotated_document(
    task_id: str,
    db: DBSession,
    current_user: CurrentUser,
) -> FileResponse:
    """下载批注文档（``<原名>.暗标检查批注.docx``）；没生成过就先生成。"""
    task = await _owned_task(task_id, current_user, db)
    info = await _ensure(task, db)
    # 与 /documents 的下载接口同一写法：FileResponse 自己按文件名写 Content-Disposition（中文名走 filename*）
    return FileResponse(path=info.path, media_type="application/octet-stream", filename=info.file_name)


__all__ = ["router"]
