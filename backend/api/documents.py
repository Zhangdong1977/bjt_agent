"""Documents API routes."""

import errno
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, UploadFile, File, status, Query
from fastapi.responses import FileResponse
from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError

from backend.api.deps import DBSession, CurrentUser, is_interior_user
from backend.config import get_settings
from backend.middleware.upload_throttle import throttled_save
from backend.models import Document, Project
from backend.schemas.document import (
    DocumentArtifactsResponse,
    DuplicateBatchAttachRequest,
    DocumentContentResponse,
    DocumentListResponse,
    DocumentResponse,
    DuplicatePairAttachRequest,
)
from backend.services.document_artifacts import (
    load_artifact_manifest,
    load_evidence_blocks,
)
from backend.utils.markdown_images import IMAGE_REF_RE

settings = get_settings()
router = APIRouter(prefix="/projects/{project_id}/documents", tags=["Documents"])

# 草稿文档 router：文档可在不关联项目时上传/解析（用户在检查页选文件即上传）
drafts_router = APIRouter(prefix="/documents", tags=["Documents"])

DOCUMENT_NOT_FOUND = "文档不存在或已被删除"
REVIEW_DOC_TYPES = {"tender", "bid"}
DUPLICATE_BID_TYPES = {"duplicate_left", "duplicate_right", "duplicate_bid"}
DUPLICATE_SOURCE_TYPES = {"duplicate_tender", "duplicate_public_reference"}
DUPLICATE_DOC_TYPES = DUPLICATE_BID_TYPES | DUPLICATE_SOURCE_TYPES
ALL_DOC_TYPES = REVIEW_DOC_TYPES | DUPLICATE_DOC_TYPES
# 暗标检查（方案化流程）的待检文档：独立的文档类型与来源标记
# （doc/workspace/49-blind-check-web-scheme.md §4.6，任务 06）。
# 与标书检查页的草稿完全隔离——只落盘、不触发 markdown 解析；不进
# GET /documents/drafts，也就不会被页面的草稿自动清理（loadDraftDocuments 会删掉
# 已解析的遗留草稿）扫到；不能 attach 到项目（doc_type 不在 ALL_DOC_TYPES、
# source 也不是 web）。来源值不要用 "web"：草稿列表、草稿配额、attach 都按
# source == "web" 圈定草稿。
BLIND_CHECK_DOC_TYPE = "blind_check"
BLIND_CHECK_DOC_SOURCE = "blind_check"
# 文件已落盘、等检查引擎读取。不用 pending（等待解析）/ parsed（多处把它当成
# 「markdown 已就绪」）——这两个状态会引导别的代码去读解析产物。
BLIND_CHECK_DOC_STATUS = "ready"
# 本期只收 docx；.doc 在上传校验里被拦下并提示另存为 .docx
BLIND_CHECK_EXTENSIONS = frozenset({"docx"})
# Production Linux/NFS limits each UTF-8 path component to 255 bytes.
MAX_STORAGE_FILENAME_BYTES = 255
INVALID_FILENAME_CHARS = frozenset('<>:"/\\|?*')
WINDOWS_RESERVED_FILENAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}
FILENAME_TOO_LONG_DETAIL = "文件名过长，请缩短文件名后重新上传"
FILENAME_INVALID_DETAIL = "文件名包含系统不支持的特殊字符，请修改文件名后重新上传"


def _decode_rfc2047_filename(filename: str | None) -> str | None:
    """还原 .NET Framework HttpClient 上传的非 ASCII 文件名。

    MultipartFormDataContent 对含中文的 filename 输出 RFC 2047 encoded-word
    （filename="=?utf-8?B?...?="），python-multipart 原样透传；不还原则
    `?` 触发非法字符校验、扩展名也丢失，中文名素材全部被 400。
    浏览器直传的 UTF-8 文件名不含 encoded-word，原样返回。
    """
    if not filename or "=?" not in filename or "?=" not in filename:
        return filename
    try:
        from email.header import decode_header, make_header

        return str(make_header(decode_header(filename)))
    except Exception:
        return filename


def _validate_upload_filename(filename: str | None) -> str:
    """Reject names that cannot be stored reliably across supported filesystems."""
    if not filename or filename in {".", ".."}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=FILENAME_INVALID_DETAIL,
        )

    if any(
        char in INVALID_FILENAME_CHARS or ord(char) < 32 or ord(char) == 127
        for char in filename
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=FILENAME_INVALID_DETAIL,
        )

    stem = Path(filename).stem
    if (
        stem.upper() in WINDOWS_RESERVED_FILENAMES
        or filename.endswith((" ", "."))
        or stem.endswith((" ", "."))
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=FILENAME_INVALID_DETAIL,
        )
    return filename


def _build_storage_filename(filename: str | None, *, timestamp: str | None = None) -> str:
    """Build a readable, filesystem-safe storage name from the original name."""
    filename = _validate_upload_filename(filename)

    source = Path(filename)
    storage_name = (
        f"{source.stem}_{timestamp or datetime.now().strftime('%Y%m%d%H%M%S')}"
        f"{source.suffix}"
    )
    try:
        storage_name_bytes = len(storage_name.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=FILENAME_INVALID_DETAIL,
        ) from exc

    if storage_name_bytes > MAX_STORAGE_FILENAME_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=FILENAME_TOO_LONG_DETAIL,
        )
    return storage_name


def _document_artifacts_response(
    document: Document,
    *,
    include_blocks: bool,
    limit: int,
) -> DocumentArtifactsResponse:
    """Load the persisted S2-0 manifest without exposing filesystem paths."""

    manifest = load_artifact_manifest(document.artifact_manifest_path)
    if manifest is None:
        # Legacy parsed documents may predate S2-0.  Return the persisted
        # coverage summary when available instead of pretending coverage is
        # complete or returning a 500 from a diagnostic endpoint.
        coverage = None
        if document.coverage_summary:
            try:
                from backend.schemas.document_artifacts import CoverageSummary

                coverage = CoverageSummary.model_validate(document.coverage_summary)
            except Exception:
                coverage = None
        return DocumentArtifactsResponse(
            document_id=document.id,
            manifest=None,
            coverage=coverage,
            blocks=[],
            block_count=0,
            truncated=False,
        )

    block_count = manifest.evidence_block_count
    blocks = (
        load_evidence_blocks(document.evidence_blocks_path, limit=limit)
        if include_blocks
        else []
    )
    return DocumentArtifactsResponse(
        document_id=document.id,
        manifest=manifest,
        coverage=manifest.coverage,
        blocks=blocks,
        block_count=block_count,
        truncated=include_blocks and len(blocks) < block_count,
    )


def _allowed_doc_types(project_type: str, duplicate_mode: str = "pair") -> set[str]:
    if project_type == "bid_wizard":
        # AI编标：招标文件（1 份）+ 素材（0..N，均走向导自己的上传端点）
        return {"tender", "material"}
    if project_type != "duplicate":
        return REVIEW_DOC_TYPES
    if duplicate_mode == "batch":
        return {"duplicate_bid", *DUPLICATE_SOURCE_TYPES}
    return {"duplicate_left", "duplicate_right", *DUPLICATE_SOURCE_TYPES}


# 上传即拒的行：parse_error 带这个前缀，与「解析期失败」的行在 SQL 里可区分（巡检用）：
#   select count(*) from documents where status='failed' and parse_error like '[上传被拒:%'
REJECTED_UPLOAD_PARSE_ERROR_PREFIX = "[上传被拒:文件头与扩展名不符] "
# 上传即拒的行不落盘：file_path 列非空，用这个标记值占位（下载接口的存在性检查自然 404）
_REJECTED_UPLOAD_FILE_PATH = "rejected:file-format-mismatch"


async def _record_rejected_upload(
    db: DBSession,
    *,
    project_id: str | None,
    owner_user_id: str,
    doc_type: str,
    original_filename: str,
    detail: str,
    source: str | None = None,
) -> None:
    """上传被文件头判型拒收时，在 documents 表留一行 status='failed'。

    复盘 §6.3：解析失败不留痕，DB 看起来 100% 成功。判型拒收发生在落盘之前，同样
    需要留痕才能统计「假 .docx」的发生次数。不抛出：留痕失败不能影响给用户的 400 响应。
    留下的行 status='failed'，不占上传配额（见 _count_uploads_toward_limit）。

    ``source`` 不传时沿用列默认值 ``web``（与此前逐字节一致）；暗标上传件传自己的
    来源标记，留痕行才不会被当成草稿、也能按来源统计。
    """
    try:
        values: dict = {
            "project_id": project_id,
            "owner_user_id": owner_user_id,
            "doc_type": doc_type,
            "original_filename": (original_filename or "")[:255],
            "file_path": _REJECTED_UPLOAD_FILE_PATH,
            "status": "failed",
            "parse_error": f"{REJECTED_UPLOAD_PARSE_ERROR_PREFIX}{detail}"[:4000],
        }
        if source is not None:
            values["source"] = source
        db.add(Document(**values))
        await db.commit()
    except Exception:
        await db.rollback()


async def _count_uploads_toward_limit(db: DBSession, **filters) -> int:
    """数某角色下占配额的文档数；``status='failed'`` 的行不占配额。

    解析失败的行现在会保留在库里（复盘 §6.3：失败留痕），若照常计数，一个坏文件就会
    永久占住名额——查重 A/B 侧各只允许一份，用户删掉失败文件之前将再也传不了。
    失败的文档不占配额，用户随时可以重传；``status`` 列有索引。
    """
    conditions = [getattr(Document, key) == value for key, value in filters.items()]
    conditions.append(Document.status != "failed")
    result = await db.execute(select(Document.id).where(and_(*conditions)))
    return len(result.scalars().all())


def _document_role_limit(project_type: str, doc_type: str) -> int:
    """Return a fail-closed per-project/draft limit for one document role."""

    if project_type == "bid_wizard":
        if doc_type == "tender":
            return 1
        if doc_type == "material":
            return settings.bid_wizard_material_max_count
        return 0
    if project_type != "duplicate":
        return settings.review_doc_role_limit
    if doc_type in {"duplicate_left", "duplicate_right"}:
        return 1
    if doc_type == "duplicate_bid":
        return 10
    if doc_type == "duplicate_tender":
        return 3
    if doc_type == "duplicate_public_reference":
        return 10
    return 0


async def verify_project_ownership(
    project_id: str,
    current_user,
    db: DBSession,
    *,
    allow_interior: bool = False,
) -> Project:
    """Verify that the project exists and the caller may access it.

    Regular users may only access their own projects. When ``allow_interior``
    is set, internal users (see :func:`is_interior_user`) may access any
    project — used by read endpoints surfaced on the experience dashboard.
    Write operations (upload/delete) must keep ``allow_interior=False`` so
    internal users cannot mutate others' data.
    """
    result = await db.execute(
        select(Project).where(Project.id == project_id)
    )
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="项目不存在或无权访问",
        )
    if allow_interior and is_interior_user(current_user):
        return project
    if project.user_id != current_user.id or project.is_deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="项目不存在或无权访问",
        )
    return project


@router.get("", response_model=DocumentListResponse)
async def list_documents(
    project_id: str,
    db: DBSession,
    current_user: CurrentUser,
) -> DocumentListResponse:
    """List all documents in a project."""
    await verify_project_ownership(project_id, current_user, db, allow_interior=True)

    result = await db.execute(
        select(Document)
        .where(Document.project_id == project_id)
        .order_by(Document.created_at.desc())
    )
    documents = result.scalars().all()
    return DocumentListResponse(documents=documents)


@router.post("", response_model=DocumentResponse, status_code=status.HTTP_201_CREATED)
async def upload_document(
    project_id: str,
    db: DBSession,
    doc_type: str = Query(..., description="文档类型：tender（招标文件）或 bid（投标文件）"),
    file: UploadFile = File(...),
    current_user: CurrentUser = None,
) -> Document:
    """Upload a document to a project.

    After uploading, the document will be automatically parsed
    to extract text content and images.
    """
    project = await verify_project_ownership(project_id, current_user, db)

    if doc_type not in _allowed_doc_types(project.project_type, project.duplicate_mode):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="文档类型与项目类型不匹配",
        )

    # Check the per-role document limit directly to avoid relationship lazy loading.
    # 解析失败（含上传即拒）的 failed 行不占配额（见 _count_uploads_toward_limit）
    existing_count = await _count_uploads_toward_limit(
        db, project_id=project_id, doc_type=doc_type
    )
    max_count = _document_role_limit(project.project_type, doc_type)
    if existing_count >= max_count:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"该类型文档已达上限（{max_count}个），请先删除后再上传",
        )

    try:
        _validate_upload_file(file)
    except UploadFileFormatMismatch as exc:
        # 留痕：documents 表留一行 status='failed'（复盘：失败不留痕则 DB 看起来 100% 成功）
        await _record_rejected_upload(
            db,
            project_id=project_id,
            owner_user_id=str(current_user.id),
            doc_type=doc_type,
            original_filename=file.filename or "",
            detail=str(exc.detail),
        )
        raise

    # Create project directory
    project_dir = settings.workspace_path / str(current_user.id) / project_id
    project_dir.mkdir(parents=True, exist_ok=True)

    # Determine subdirectory based on doc_type
    subdir = doc_type
    doc_dir = project_dir / subdir
    doc_dir.mkdir(exist_ok=True)

    file_path = Path(await _save_upload_file(file, doc_dir, fsync=False))

    # Create document record
    document = Document(
        project_id=project_id,
        doc_type=doc_type,
        original_filename=file.filename,
        file_path=str(file_path),
        status="pending",
    )
    db.add(document)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        file_path.unlink(missing_ok=True)
        if project.project_type == "duplicate" and doc_type in {"duplicate_left", "duplicate_right"}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="查重项目每侧仅允许上传一份文件",
            ) from exc
        raise
    await db.refresh(document)

    # Commit transaction before triggering async task to ensure document is visible
    await db.commit()

    # Trigger document parsing task
    from backend.tasks.document_parser import parse_document
    parse_document.delay(document.id)

    return document


@router.get("/{document_id}/content")
async def get_document_content(
    project_id: str,
    document_id: str,
    db: DBSession,
    current_user: CurrentUser,
) -> DocumentContentResponse:
    """Get the parsed content of a document."""
    await verify_project_ownership(project_id, current_user, db, allow_interior=True)

    result = await db.execute(
        select(Document)
        .where(Document.id == document_id, Document.project_id == project_id)
    )
    document = result.scalar_one_or_none()
    if not document:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=DOCUMENT_NOT_FOUND,
        )

    if document.status != "parsed":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"文档尚未解析完成，当前状态：{document.status}",
        )

    # Determine content format based on file extension
    file_ext = Path(document.file_path).suffix.lower()

    content = ""
    content_format = "html"
    images = []

    if file_ext in [".docx", ".doc", ".pdf", ".xlsx"] or file_ext in MARKDOWN_FILE_EXTS:
        # Return Markdown content for DOCX/PDF/XLSX/MD files
        content_format = "markdown"
        workspace_dir = settings.workspace_path
        workspace_rel_path = ""
        if document.parsed_markdown_path and Path(document.parsed_markdown_path).exists():
            content = Path(document.parsed_markdown_path).read_text(encoding="utf-8")
            # Fix relative image paths in markdown to use /files/ URLs
            if document.parsed_images_dir and Path(document.parsed_images_dir).exists():
                workspace_rel_path = Path(document.parsed_images_dir).relative_to(workspace_dir).parent
                import re
                def fix_markdown_img_src(match):
                    alt_text = match.group(1)
                    src = match.group(2)
                    # Skip external URLs
                    if src.startswith(('http://', 'https://')):
                        return match.group(0)
                    # Already rewritten
                    if src.startswith('/files/'):
                        return match.group(0)
                    # Absolute local path within workspace -> rewrite to /files/ URL
                    abs_workspace = str(workspace_dir)
                    if src.startswith(abs_workspace):
                        rel = Path(src).relative_to(workspace_dir)
                        return f"![{alt_text}](/files/{rel})"
                    # Relative path -> prefix with workspace rel path
                    new_src = f"/files/{workspace_rel_path}/{src}"
                    return f"![{alt_text}]({new_src})"
                content = IMAGE_REF_RE.sub(fix_markdown_img_src, content)
        elif document.parsed_html_path and Path(document.parsed_html_path).exists():
            # Fallback to HTML if markdown is not available (legacy DOCX)
            content_format = "html"
            html_content = Path(document.parsed_html_path).read_text(encoding="utf-8")

            # Fix relative image paths in HTML to use /files/ URLs
            workspace_dir = settings.workspace_path
            if document.parsed_images_dir and Path(document.parsed_images_dir).exists():
                import re

                workspace_rel_path = Path(document.parsed_images_dir).relative_to(workspace_dir).parent

                def fix_img_src(match):
                    img_tag = match.group(0)
                    src_match = re.search(r'src=["\']([^"\']+)["\']', img_tag)
                    if not src_match:
                        return img_tag
                    src = src_match.group(1)
                    if src.startswith(('http://', 'https://')):
                        return img_tag
                    if src.startswith('/files/'):
                        return img_tag
                    abs_workspace = str(workspace_dir)
                    if src.startswith(abs_workspace):
                        rel = Path(src).relative_to(workspace_dir)
                        new_src = f"/files/{rel}"
                        return img_tag.replace(f'"{src}"', f'"{new_src}"').replace(f"'{src}'", f"'{new_src}'")
                    new_src = f"/files/{workspace_rel_path}/{src}"
                    return img_tag.replace(f'"{src}"', f'"{new_src}"').replace(f"'{src}'", f"'{new_src}'")

                html_content = re.sub(r'<img[^>]+>', fix_img_src, html_content)
            content = html_content

        # Get image paths
        workspace_dir = settings.workspace_path
        if document.parsed_images_dir and Path(document.parsed_images_dir).exists():
            for p in Path(document.parsed_images_dir).iterdir():
                if p.is_file():
                    rel_path = p.relative_to(workspace_dir)
                    images.append(f"/files/{rel_path}")

    return DocumentContentResponse(content=content, images=images, format=content_format)


@router.get("/{document_id}", response_model=DocumentResponse)
async def get_document(
    project_id: str,
    document_id: str,
    db: DBSession,
    current_user: CurrentUser,
) -> Document:
    """Get a document by ID."""
    await verify_project_ownership(project_id, current_user, db, allow_interior=True)

    result = await db.execute(
        select(Document)
        .where(Document.id == document_id, Document.project_id == project_id)
    )
    document = result.scalar_one_or_none()
    if not document:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=DOCUMENT_NOT_FOUND,
        )
    return document


@router.get("/{document_id}/download")
async def download_document(
    project_id: str,
    document_id: str,
    db: DBSession,
    current_user: CurrentUser,
) -> FileResponse:
    """Download the original uploaded file of a document.

    Interior users (experience dashboard) may download any user's
    document to retrieve the source attachments of a review task; write
    operations remain restricted to the owner via ``verify_project_ownership``.
    """
    await verify_project_ownership(project_id, current_user, db, allow_interior=True)

    result = await db.execute(
        select(Document)
        .where(Document.id == document_id, Document.project_id == project_id)
    )
    document = result.scalar_one_or_none()
    if not document:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=DOCUMENT_NOT_FOUND,
        )

    file_path = Path(document.file_path)
    if not file_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="附件原件不存在或已被清理",
        )

    # media_type 用空串让 FileResponse 走 filename 后缀推断；避免对 doc/docx
    # 等类型硬编码错误的 MIME 导致浏览器拒绝下载。
    return FileResponse(
        path=str(file_path),
        media_type="application/octet-stream",
        filename=document.original_filename,
    )


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    project_id: str,
    document_id: str,
    db: DBSession,
    current_user: CurrentUser,
) -> None:
    """Delete a document."""
    await verify_project_ownership(project_id, current_user, db)

    result = await db.execute(
        select(Document)
        .where(Document.id == document_id, Document.project_id == project_id)
    )
    document = result.scalar_one_or_none()
    if not document:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=DOCUMENT_NOT_FOUND,
        )

    # Delete physical file if exists
    file_path = Path(document.file_path)
    if file_path.exists():
        file_path.unlink()

    await db.delete(document)


# ============================================================
# 草稿文档（独立于项目）：选文件即上传解析，点「开始检查」时才关联到项目
# ============================================================

# 2026-11-03 移除 "doc"：解析器（mammoth）仅支持 OOXML 的 .docx，.doc（Word 97-2003
# 二进制）落盘后解析必败（素材索引还会计费）；.xls 同理从未进过白名单。
# 前端 utils/uploadValidation.ts 在选文件阶段同步拦截并提示另存为 .docx/.xlsx。
SUPPORTED_EXTENSIONS = {"pdf", "docx", "xlsx"}
# 图片素材（AI编标 material 上传放开，反馈⑩）：解析任务对整图走 OCR（document_parser._parse_image_with_ocr）
IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "bmp", "webp"}
# Markdown 素材（2026-10-23）：仅 AI编标 material 上传放开，正文直读为 parsed.md；
# 文档检查（tender/bid 等）仍用 SUPPORTED_EXTENSIONS
MARKDOWN_EXTENSIONS = {"md", "markdown"}
# 上述 md 后缀的文件名形式（带点），内容预览按 markdown 返回
MARKDOWN_FILE_EXTS = {f".{ext}" for ext in MARKDOWN_EXTENSIONS}

# 文件头判型（2026-11-28，复盘 §6.3）：改扩展名的旧 .doc（OLE 头 D0 CF 11 E0）落盘后
# 解析必败（File is not a zip file），用户只看到一句英文报错且反复重传——11-04 一个用户
# 一次 13 个全失败后删了项目。上传时按首部字节判型，给出可读提示。
# 值 = 可接受的首部签名元组（任一命中即通过）。
_MAGIC_SIGNATURES: dict[str, tuple[bytes, ...]] = {
    # OOXML 均为 zip 容器；只认局部文件头 PK\x03\x04，空包/spanned 头不是合法 Office 文档
    "docx": (b"PK\x03\x04",),
    "xlsx": (b"PK\x03\x04",),
    # PDF 头可在前 1024 字节内（规范允许前置字节）；首部直接是 %PDF- 的占绝大多数
    "pdf": (b"%PDF-",),
    "png": (b"\x89PNG\r\n\x1a\n",),
    "jpg": (b"\xff\xd8\xff",),
    "jpeg": (b"\xff\xd8\xff",),
    "bmp": (b"BM",),
    "webp": (b"RIFF",),
}
# 声明扩展名 → 实际内容（按首部判定），用于生成「文件实为 X」的可读提示
_MAGIC_KIND_HINTS: tuple[tuple[bytes, str], ...] = (
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "旧版 .doc/.xls 等 Office 97-2003 文件"),
    (b"PK\x03\x04", "zip 压缩包"),
    (b"%PDF-", "PDF 文件"),
    (b"{\\rtf", "RTF 文档"),
    (b"<html", "HTML 网页文件"),
    (b"<!DOCTYPE html", "HTML 网页文件"),
)
FILE_FORMAT_MISMATCH = "FILE_FORMAT_MISMATCH"
# 旧版二进制 Office 的可读提示：按声明扩展名给出另存为建议
_LEGACY_OFFICE_HINT = {
    "docx": "文件实为旧版 .doc（Word 97-2003），请用 Word 打开后另存为 .docx 再上传",
    "xlsx": "文件实为旧版 .xls（Excel 97-2003），请用 Excel 打开后另存为 .xlsx 再上传",
}


class UploadFileFormatMismatch(HTTPException):
    """上传文件的扩展名与文件头不符。

    ``status_code`` 恒为 400、``detail`` 为可直接展示给用户的中文文案（前端 XHR 上传把
    ``detail`` 原样当错误文案显示，故必须是字符串而不是对象）；错误码放在 ``code`` 上。
    调用方据 ``code`` 决定是否在 ``documents`` 表留一行 ``status='failed'``（复盘：解析
    失败不留痕，DB 看起来 100% 成功）。
    """

    def __init__(self, detail: str) -> None:
        super().__init__(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)
        self.code = FILE_FORMAT_MISMATCH


def _detect_magic_kind(head: bytes) -> str | None:
    """按文件首部返回可读的内容类型描述；识别不出返回 None。"""
    lowered = head[:64].lstrip().lower()
    for signature, hint in _MAGIC_KIND_HINTS:
        if head.startswith(signature) or lowered.startswith(signature):
            return hint
    return None


def _validate_upload_magic(file: "UploadFile", file_ext: str) -> None:
    """声明扩展名与文件首部不符时抛 :class:`UploadFileFormatMismatch`。

    只读首 8 字节，读完 ``seek(0)`` 复位——后续 ``throttled_save`` 从头读，不复位会把
    落盘文件截掉头部。无法读取（非可 seek 流等）时放行，交给解析器兜底：判型是提示性的，
    不能因为读不了头把合法上传拒掉。
    """
    signatures = _MAGIC_SIGNATURES.get(file_ext)
    if not signatures:
        # md/markdown 等文本格式无固定签名，不判
        return
    head = b""
    try:
        head = file.file.read(1024)
        file.file.seek(0)
    except Exception:
        try:
            file.file.seek(0)
        except Exception:
            pass
        return
    if not head:
        return
    if any(head.startswith(signature) for signature in signatures):
        return
    kind = _detect_magic_kind(head)
    # 只有首部确实是 OLE 时才说"文件实为旧版 .doc/.xls"：按扩展名硬套会把 RTF、下载损坏的
    # docx 也说成旧版 .doc，用户照着提示另存为也解决不了。
    if kind is None:
        kind = "无法识别的文件内容"
        hint = (
            f"文件内容与扩展名 .{file_ext} 不符（首部不是有效的 .{file_ext}），"
            f"文件可能已损坏或不完整，请重新导出为 .{file_ext} 后上传"
        )
    elif kind.startswith("旧版") and file_ext in _LEGACY_OFFICE_HINT:
        hint = _LEGACY_OFFICE_HINT[file_ext]
    else:
        hint = (
            f"文件内容与扩展名 .{file_ext} 不符（首部像{kind}），"
            f"请确认文件未损坏，或重新导出为 .{file_ext} 后上传"
        )
    raise UploadFileFormatMismatch(hint)


def _validate_upload_file(
    file: UploadFile,
    allowed_extensions: set[str] | None = None,
    allowed_hint: str = "PDF、DOCX 或 XLSX",
) -> None:
    """上传文件的通用校验：先大小，再校验文件名、扩展名和文件头。

    allowed_extensions 为 None 时用文档白名单；素材等放宽场景传入扩集
    （如 SUPPORTED_EXTENSIONS | IMAGE_EXTENSIONS）并同步 allowed_hint 文案。"""
    file.file.seek(0, 2)
    file_size = file.file.tell()
    file.file.seek(0)

    if file_size == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="文件内容为空，请重新选择文件",
        )
    if file_size > settings.max_upload_size_bytes:
        max_mb = settings.max_upload_size_mb
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"文件过大（{file_size / (1024*1024):.2f} MB），最大支持 {max_mb} MB",
        )

    _validate_upload_filename(file.filename)
    file_ext = Path(file.filename).suffix.lower().lstrip(".")
    allowed = allowed_extensions if allowed_extensions is not None else SUPPORTED_EXTENSIONS
    if file_ext not in allowed:
        detail = f"暂不支持 {file_ext or '未知'} 格式，请上传 {allowed_hint} 文件"
        if file_ext in {"doc", "xls"}:
            detail += f"；{file_ext} 为 Office 97-2003 旧版二进制格式，请先另存为 .docx/.xlsx 后再上传"
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=detail,
        )

    # 扩展名合法，再核文件头与扩展名是否相符（OLE 改名的假 .docx 在这里被拦下）
    _validate_upload_magic(file, file_ext)


async def _save_upload_file(
    file: UploadFile,
    doc_dir: Path,
    *,
    fsync: bool = True,
) -> str:
    """把上传文件保存到指定目录，返回绝对路径。

    写完后 fsync 强制把数据刷到磁盘（NFS 场景下确保写已传播到 server，
    对其它 client 可见），避免「上传后 parser 跨节点读不到文件」的竞态。
    通过 throttled_save 实现单连接上传限速（见 settings.upload_bytes_per_sec）。
    """
    doc_dir.mkdir(parents=True, exist_ok=True)
    unique_filename = _build_storage_filename(file.filename)
    file_path = doc_dir / unique_filename
    try:
        await throttled_save(
            file,
            file_path,
            bytes_per_sec=settings.upload_bytes_per_sec,
            fsync=fsync,
        )
    except OSError as exc:
        if exc.errno == errno.ENAMETOOLONG or getattr(exc, "winerror", None) == 206:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=FILENAME_TOO_LONG_DETAIL,
            ) from exc
        if getattr(exc, "winerror", None) == 123:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=FILENAME_INVALID_DETAIL,
            ) from exc
        raise
    return str(file_path)


@drafts_router.post("/upload", response_model=DocumentResponse, status_code=status.HTTP_201_CREATED)
async def upload_draft_document(
    db: DBSession,
    doc_type: str = Query(
        ...,
        description=(
            "文档类型：tender、bid、duplicate_left、duplicate_right、"
            "duplicate_bid、duplicate_tender 或 duplicate_public_reference"
        ),
    ),
    file: UploadFile = File(...),
    current_user: CurrentUser = None,
) -> Document:
    """上传草稿文档（不关联项目），上传后自动开始解析。

    用户在标书检查页选文件时立即调用此接口；点「开始检查」创建项目后，
    再通过 /documents/{doc_id}/attach 把草稿文档关联到项目。
    """
    if doc_type not in ALL_DOC_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="文档类型不正确",
        )

    # 数量上限一律排除「上传即被文件头判型拒收」的 failed 行（不占草稿配额，见
    # _count_uploads_toward_limit）
    draft_scope = {
        "owner_user_id": current_user.id,
        "project_id": None,
        "source": "web",
    }

    if doc_type in {"duplicate_left", "duplicate_right"}:
        existing_count = await _count_uploads_toward_limit(db, **draft_scope, doc_type=doc_type)
        if existing_count > 0:
            side = "A方" if doc_type == "duplicate_left" else "B方"
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{side}仅允许上传一份文件，请先删除原文件",
            )

    if doc_type in {"tender", "bid"}:
        existing_count = await _count_uploads_toward_limit(db, **draft_scope, doc_type=doc_type)
        tender_bid_limit = _document_role_limit("review", doc_type)
        if existing_count >= tender_bid_limit:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"该类型文档已达上限（{tender_bid_limit}个），请先删除后再上传",
            )

    if doc_type in {"duplicate_bid", "duplicate_tender", "duplicate_public_reference"}:
        existing_count = await _count_uploads_toward_limit(db, **draft_scope, doc_type=doc_type)
        if existing_count >= _document_role_limit("duplicate", doc_type):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="该查重文档类型已达到草稿上限，请先删除后再上传",
            )

    try:
        _validate_upload_file(file)
    except UploadFileFormatMismatch as exc:
        # 留痕：documents 表留一行 status='failed'（复盘：失败不留痕则 DB 看起来 100% 成功）
        await _record_rejected_upload(
            db,
            project_id=None,
            owner_user_id=str(current_user.id),
            doc_type=doc_type,
            original_filename=file.filename or "",
            detail=str(exc.detail),
        )
        raise

    # 草稿文档落盘到 workspace/{user_id}/_drafts/{doc_type}/
    draft_dir = settings.workspace_path / str(current_user.id) / "_drafts" / doc_type
    file_path = await _save_upload_file(file, draft_dir)

    document = Document(
        project_id=None,
        owner_user_id=current_user.id,
        doc_type=doc_type,
        original_filename=file.filename,
        file_path=file_path,
        status="pending",
    )
    db.add(document)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        Path(file_path).unlink(missing_ok=True)
        if doc_type in {"duplicate_left", "duplicate_right"}:
            side = "A方" if doc_type == "duplicate_left" else "B方"
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{side}仅允许上传一份文件，请先删除原文件",
            ) from exc
        raise
    await db.refresh(document)
    await db.commit()

    from backend.tasks.document_parser import parse_document
    parse_document.delay(document.id)

    return document


@drafts_router.post(
    "/blind-check",
    response_model=DocumentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_blind_check_document(
    db: DBSession,
    file: UploadFile = File(...),
    current_user: CurrentUser = None,
) -> Document:
    """上传暗标检查的待检文档（方案化流程）：multipart 的 ``file``，本期只收 docx。

    与 ``/documents/upload`` 的草稿不同——这里**只落盘**，不触发 markdown 解析；
    文档用独立的类型 / 来源标记（见 ``BLIND_CHECK_DOC_TYPE``），不进标书检查页的
    草稿列表，也不会被草稿自动清理删除。文件校验与草稿上传是同一套
    （:func:`_validate_upload_file`）：大小、文件名、扩展名、文件头与扩展名一致。
    发起检查用 ``POST /api/blind-check/scheme/tasks``，把这里返回的 ``id`` 作为 ``document_id``。
    """
    # 插件端（.NET HttpClient）上传的中文名是 RFC 2047 encoded-word；浏览器直传原名不动
    file.filename = _decode_rfc2047_filename(file.filename)
    try:
        _validate_upload_file(
            file, allowed_extensions=BLIND_CHECK_EXTENSIONS, allowed_hint="DOCX"
        )
    except UploadFileFormatMismatch as exc:
        # 留痕：同草稿上传，documents 表留一行 status='failed'（带暗标来源标记）
        await _record_rejected_upload(
            db,
            project_id=None,
            owner_user_id=str(current_user.id),
            doc_type=BLIND_CHECK_DOC_TYPE,
            original_filename=file.filename or "",
            detail=str(exc.detail),
            source=BLIND_CHECK_DOC_SOURCE,
        )
        raise

    # 落盘到 workspace/{user_id}/_blind_check/：与 _drafts / _api 并列的无项目目录。
    # 不放在 workspace/blind-check/<task_id>——那是旧流程按任务建的服务目录。
    blind_dir = settings.workspace_path / str(current_user.id) / "_blind_check"
    file_path = await _save_upload_file(file, blind_dir)

    document = Document(
        project_id=None,
        owner_user_id=current_user.id,
        source=BLIND_CHECK_DOC_SOURCE,
        doc_type=BLIND_CHECK_DOC_TYPE,
        original_filename=file.filename,
        file_path=file_path,
        status=BLIND_CHECK_DOC_STATUS,
    )
    db.add(document)
    try:
        await db.flush()
    except Exception:
        # 行没进库就不留孤儿文件
        await db.rollback()
        Path(file_path).unlink(missing_ok=True)
        raise
    await db.refresh(document)
    await db.commit()
    # 这里故意不派发 parse_document：暗标检查读的是 docx 本身（任务 07 的引擎），
    # 不是 markdown 解析产物。
    return document


@drafts_router.get("/drafts", response_model=DocumentListResponse)
async def list_draft_documents(
    db: DBSession,
    current_user: CurrentUser,
) -> DocumentListResponse:
    """列出当前用户的所有草稿文档（project_id IS NULL，仅 Web 通道上传）。

    暗标检查的待检文档不在其中（``source`` 标记已不同，这里再按类型显式排除一次）：
    标书检查页靠这个列表做草稿自动清理——已解析的遗留草稿会被删掉，暗标上传件绝不能被它扫到。
    """
    result = await db.execute(
        select(Document).where(
            Document.owner_user_id == current_user.id,
            Document.project_id.is_(None),
            Document.source == "web",
            Document.doc_type != BLIND_CHECK_DOC_TYPE,
        ).order_by(Document.created_at.desc())
    )
    documents = result.scalars().all()
    return DocumentListResponse(documents=documents)


@drafts_router.post("/{document_id}/attach", response_model=DocumentResponse)
async def attach_draft_document(
    document_id: str,
    db: DBSession,
    current_user: CurrentUser,
    project_id: str = Query(..., description="要关联到的项目 ID"),
) -> Document:
    """把草稿文档关联到项目（点「开始检查」创建项目后调用）。

    仅更新 document.project_id，不移动文件——解析产物用绝对路径存库，
    审查/预览直接读绝对路径，不依赖目录结构。
    """
    # 校验项目归属
    project_result = await db.execute(select(Project).where(Project.id == project_id))
    project = project_result.scalar_one_or_none()
    if not project or project.user_id != current_user.id or project.is_deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="项目不存在或无权访问",
        )

    allowed_types = _allowed_doc_types(project.project_type, project.duplicate_mode)

    result = await db.execute(select(Document).where(Document.id == document_id))
    document = result.scalar_one_or_none()
    if not document:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=DOCUMENT_NOT_FOUND,
        )
    # 仅允许归属当前用户的草稿文档被关联；开放通道（API）上传的文档不进 Web 项目
    if (
        document.owner_user_id != current_user.id
        or document.project_id is not None
        or (document.source or "web") != "web"
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该文档不可关联（非草稿或不属于当前用户）",
        )
    if document.doc_type not in allowed_types:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="文档类型与项目类型不匹配",
        )
    existing_result = await db.execute(
        select(Document).where(
            Document.project_id == project_id,
            Document.doc_type == document.doc_type,
        )
    )
    existing_count = len(existing_result.scalars().all())
    role_limit = _document_role_limit(project.project_type, document.doc_type)
    if existing_count >= role_limit:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"该类型文档已达上限（{role_limit}个），请先删除后再上传",
        )

    document.project_id = project_id
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="查重文档关联冲突，请刷新后重试",
        ) from exc
    await db.refresh(document)
    return document


@router.get("/{document_id}/artifacts", response_model=DocumentArtifactsResponse)
async def get_document_artifacts(
    project_id: str,
    document_id: str,
    db: DBSession,
    current_user: CurrentUser,
    include_blocks: bool = Query(False, description="是否返回证据块明细"),
    limit: int = Query(200, ge=1, le=2000, description="证据块返回上限"),
) -> DocumentArtifactsResponse:
    """Return parser coverage and deterministic evidence artifacts.

    This endpoint is readable by the document owner and internal users.  The
    response contains hashes and filenames, never absolute workspace paths.
    """

    await verify_project_ownership(project_id, current_user, db, allow_interior=True)
    result = await db.execute(
        select(Document).where(Document.id == document_id, Document.project_id == project_id)
    )
    document = result.scalar_one_or_none()
    if not document:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=DOCUMENT_NOT_FOUND)
    return _document_artifacts_response(document, include_blocks=include_blocks, limit=limit)


@router.post("/attach-duplicate-pair", response_model=list[DocumentResponse])
async def attach_duplicate_pair(
    payload: DuplicatePairAttachRequest,
    project_id: str,
    db: DBSession,
    current_user: CurrentUser,
) -> list[Document]:
    """Atomically attach one parsed A-side and one parsed B-side draft."""
    project = await verify_project_ownership(project_id, current_user, db)
    if project.project_type != "duplicate":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="仅查重项目可以关联 A/B 文档对",
        )
    if payload.left_document_id == payload.right_document_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A 方和 B 方必须是两份不同文档",
        )

    requested_ids = {
        payload.left_document_id,
        payload.right_document_id,
        *payload.source_document_ids,
    }
    if len(requested_ids) != 2 + len(payload.source_document_ids):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="关联文档列表中存在重复文档",
        )
    rows = await db.execute(
        select(Document).where(Document.id.in_(requested_ids)).with_for_update()
    )
    documents = list(rows.scalars().all())
    by_id = {document.id: document for document in documents}
    left = by_id.get(payload.left_document_id)
    right = by_id.get(payload.right_document_id)
    expected = ((left, "duplicate_left", "A方"), (right, "duplicate_right", "B方"))
    for document, expected_type, side_name in expected:
        if (
            document is None
            or document.owner_user_id != current_user.id
            or document.project_id is not None
            or document.doc_type != expected_type
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{side_name}文档不可关联或文档角色不正确",
            )
        if document.status != "parsed":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{side_name}文档尚未解析完成",
            )

    sources = [by_id.get(document_id) for document_id in payload.source_document_ids]
    source_counts = {"duplicate_tender": 0, "duplicate_public_reference": 0}
    for document in sources:
        if (
            document is None
            or document.owner_user_id != current_user.id
            or document.project_id is not None
            or document.doc_type not in DUPLICATE_SOURCE_TYPES
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="来源文档不可关联或文档角色不正确",
            )
        if document.status != "parsed":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"来源文档 {document.original_filename} 尚未解析完成",
            )
        source_counts[document.doc_type] += 1
        if source_counts[document.doc_type] > _document_role_limit(
            project.project_type, document.doc_type
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="来源文档数量超过上限",
            )
    existing = await db.execute(
        select(Document).where(
            Document.project_id == project_id,
            Document.doc_type.in_({"duplicate_left", "duplicate_right"}),
        )
    )
    if existing.scalars().first() is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="查重项目已经关联 A/B 文档",
        )

    left.project_id = project_id
    right.project_id = project_id
    for source in sources:
        source.project_id = project_id
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="查重项目每侧仅允许关联一份文件",
        ) from exc
    await db.refresh(left)
    await db.refresh(right)
    for source in sources:
        await db.refresh(source)
    return [left, right, *sources]


@router.post("/attach-duplicate-batch", response_model=list[DocumentResponse])
async def attach_duplicate_batch(
    payload: DuplicateBatchAttachRequest,
    project_id: str,
    db: DBSession,
    current_user: CurrentUser,
) -> list[Document]:
    """Atomically attach 3–10 parsed duplicate_bid drafts and optional sources."""

    project = await verify_project_ownership(project_id, current_user, db)
    if not settings.duplicate_batch_enabled:
        raise HTTPException(status_code=403, detail="batch duplicate mode is disabled")
    if project.project_type != "duplicate" or project.duplicate_mode != "batch":
        raise HTTPException(status_code=400, detail="当前项目不是批量查重模式")
    member_ids = [item.document_id for item in payload.members]
    if len(set(member_ids)) != len(member_ids):
        raise HTTPException(status_code=400, detail="批量文档列表中存在重复文档")
    source_ids = list(payload.source_document_ids)
    if len(set(source_ids)) != len(source_ids):
        raise HTTPException(status_code=400, detail="批量来源文档列表中存在重复文档")
    if set(member_ids) & set(source_ids):
        raise HTTPException(status_code=400, detail="投标文档和来源文档不能重复")
    requested_ids = set(member_ids) | set(source_ids)
    rows = await db.execute(
        select(Document).where(Document.id.in_(requested_ids)).with_for_update()
    )
    by_id = {document.id: document for document in rows.scalars().all()}
    members: list[Document] = []
    ordinals: set[int] = set()
    party_keys: set[str] = set()
    for index, item in enumerate(payload.members):
        document = by_id.get(item.document_id)
        ordinal = item.ordinal if item.ordinal is not None else index
        if ordinal in ordinals:
            raise HTTPException(status_code=400, detail="批量文档顺序不能重复")
        ordinals.add(ordinal)
        if (
            document is None
            or document.owner_user_id != current_user.id
            or document.project_id is not None
            or document.doc_type != "duplicate_bid"
            or document.status not in {"parsed", "failed"}
        ):
            raise HTTPException(status_code=400, detail="批量投标文档不可关联或尚未解析完成")
        party_key = (item.party_key or f"party-{ordinal + 1}").strip()
        if not party_key or party_key in party_keys:
            raise HTTPException(status_code=400, detail="批量文档投标人标签不能为空或重复")
        party_keys.add(party_key)
        document.duplicate_party_key = party_key
        document.duplicate_display_name = (
            item.display_name or document.original_filename
        ).strip()
        document.duplicate_ordinal = ordinal
        members.append(document)

    sources: list[Document] = []
    source_counts = {"duplicate_tender": 0, "duplicate_public_reference": 0}
    for source_id in source_ids:
        document = by_id.get(source_id)
        if (
            document is None
            or document.owner_user_id != current_user.id
            or document.project_id is not None
            or document.doc_type not in DUPLICATE_SOURCE_TYPES
            or document.status != "parsed"
        ):
            raise HTTPException(status_code=400, detail="批量来源文档不可关联或尚未解析完成")
        source_counts[document.doc_type] += 1
        if source_counts[document.doc_type] > _document_role_limit(
            project.project_type, document.doc_type
        ):
            raise HTTPException(status_code=400, detail="批量来源文档数量超过上限")
        sources.append(document)

    existing = await db.execute(
        select(Document).where(
            Document.project_id == project_id,
            Document.doc_type.in_({"duplicate_bid", "duplicate_left", "duplicate_right"}),
        )
    )
    if existing.scalars().first() is not None:
        raise HTTPException(status_code=400, detail="查重项目已经关联投标文档")

    for document in [*members, *sources]:
        document.project_id = project_id
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail="批量文档关联冲突，请刷新后重试") from exc
    for document in [*members, *sources]:
        await db.refresh(document)
    return [*members, *sources]


@drafts_router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_draft_document(
    document_id: str,
    db: DBSession,
    current_user: CurrentUser,
) -> None:
    """删除草稿文档（仅限 project_id IS NULL 的草稿）。"""
    result = await db.execute(select(Document).where(Document.id == document_id))
    document = result.scalar_one_or_none()
    if not document:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=DOCUMENT_NOT_FOUND,
        )
    if document.owner_user_id != current_user.id or document.project_id is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该文档不可删除（非草稿或不属于当前用户）",
        )
    # 暗标检查的待检文档不在这里删：进行中的检查正在读它，删了任务会以「待检文档不在了」失败；
    # 到期后由归档下线工具按保留期处理（任务 25）
    if document.doc_type == BLIND_CHECK_DOC_TYPE or document.source == BLIND_CHECK_DOC_SOURCE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="暗标检查的待检文档由系统按保留期管理，不能在这里删除",
        )

    file_path = Path(document.file_path)
    if file_path.exists():
        file_path.unlink()

    await db.delete(document)


@drafts_router.get("/{document_id}/content")
async def get_draft_document_content(
    document_id: str,
    db: DBSession,
    current_user: CurrentUser,
) -> DocumentContentResponse:
    """获取草稿文档的解析内容（用于解析完成后预览）。"""
    result = await db.execute(select(Document).where(Document.id == document_id))
    document = result.scalar_one_or_none()
    if not document:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=DOCUMENT_NOT_FOUND,
        )
    if document.owner_user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权访问该文档",
        )
    if document.status != "parsed":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"文档尚未解析完成，当前状态：{document.status}",
        )

    # 复用项目文档的内容读取逻辑（基于绝对路径，与 project_id 无关）
    file_ext = Path(document.file_path).suffix.lower()
    content = ""
    content_format = "html"
    images = []

    if file_ext in [".docx", ".doc", ".pdf", ".xlsx"] or file_ext in MARKDOWN_FILE_EXTS:
        content_format = "markdown"
        workspace_dir = settings.workspace_path
        workspace_rel_path = ""
        if document.parsed_markdown_path and Path(document.parsed_markdown_path).exists():
            content = Path(document.parsed_markdown_path).read_text(encoding="utf-8")
            if document.parsed_images_dir and Path(document.parsed_images_dir).exists():
                workspace_rel_path = Path(document.parsed_images_dir).relative_to(workspace_dir).parent
                import re

                def fix_markdown_img_src(match):
                    alt_text = match.group(1)
                    src = match.group(2)
                    if src.startswith(("http://", "https://")):
                        return match.group(0)
                    if src.startswith("/files/"):
                        return match.group(0)
                    abs_workspace = str(workspace_dir)
                    if src.startswith(abs_workspace):
                        rel = Path(src).relative_to(workspace_dir)
                        return f"![{alt_text}](/files/{rel})"
                    new_src = f"/files/{workspace_rel_path}/{src}"
                    return f"![{alt_text}]({new_src})"

                content = IMAGE_REF_RE.sub(fix_markdown_img_src, content)
        elif document.parsed_html_path and Path(document.parsed_html_path).exists():
            content_format = "html"
            content = Path(document.parsed_html_path).read_text(encoding="utf-8")

        if document.parsed_images_dir and Path(document.parsed_images_dir).exists():
            for p in Path(document.parsed_images_dir).iterdir():
                if p.is_file():
                    rel_path = p.relative_to(workspace_dir)
                    images.append(f"/files/{rel_path}")

    return DocumentContentResponse(content=content, images=images, format=content_format)


@drafts_router.get("/{document_id}/artifacts", response_model=DocumentArtifactsResponse)
async def get_draft_document_artifacts(
    document_id: str,
    db: DBSession,
    current_user: CurrentUser,
    include_blocks: bool = Query(False, description="是否返回证据块明细"),
    limit: int = Query(200, ge=1, le=2000, description="证据块返回上限"),
) -> DocumentArtifactsResponse:
    """Return S2-0 artifacts for an owned, project-less draft document."""

    result = await db.execute(
        select(Document).where(
            Document.id == document_id,
            Document.owner_user_id == current_user.id,
            Document.project_id.is_(None),
        )
    )
    document = result.scalar_one_or_none()
    if not document:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=DOCUMENT_NOT_FOUND)
    return _document_artifacts_response(document, include_blocks=include_blocks, limit=limit)
