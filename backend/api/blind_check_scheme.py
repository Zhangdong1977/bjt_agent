"""检查方案（方案化流程）的粘贴解析 / 上传要求文档解析 / 编辑校验 / 检测项目录接口（任务 05、10）。

- ``POST /blind-check/scheme/parse``：粘贴的要求原文 → 检查项（每项带原文出处）+ 未解析的原句。
  调一次模型，**不计费**（不走计费预检）；用量按登录用户记到现有 ai_usage_records（任务号为空）。
- ``POST /blind-check/scheme/parse-document``：上传的要求文档（docx / pdf / txt）→ 同一张检查项列表。
  同步处理：抽文字 → 定位暗标相关章节 → 分块交给粘贴解析再合并。文档不落库、不建 documents 行、
  不进 Celery、不做 OCR，文件只在系统临时目录里过一遍（任务 10）。
- ``POST /blind-check/scheme/validate``：编辑后的检查项 → 规范化结果 + 逐项错误 + 互相矛盾的检查项（任务 11）。纯服务端计算，不调模型。
- ``GET /blind-check/scheme/catalog``：检测项目录（「添加检查项」的选项、每项「能否自动检查」）。

两个解析接口按登录用户限频（任务 36，``services/blind_check_parse_limiter.py``）：分钟窗 + 天窗，先到哪个上限
按哪个拒，超限回 429 + ``Retry-After``，被限的请求不调模型；Redis 不可用时放行。数值在配置里。
validate / catalog 不调模型，不限频。

登录校验沿用 ``CurrentUser``；响应直接返回模型（与 ``api/blind_check.py`` 同一风格）。
模型调用失败或输出不是结构化数据时返回可读的 502 / 503 / 504，不报 500。
"""

from __future__ import annotations

import logging
import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile, status

from backend.api import documents as documents_api
from backend.api.deps import CurrentUser
from backend.schemas.blind_check_scheme import (
    SchemeCatalogResponse,
    SchemeDocumentParseResponse,
    SchemeParseRequest,
    SchemeParseResponse,
    SchemeValidateRequest,
    SchemeValidateResponse,
)
from backend.services import blind_check_scheme_doc
from backend.services.blind_check_parse_limiter import PARSE, PARSE_DOCUMENT, check_parse_rate_limit
from backend.services.blind_check_scheme_conflicts import conflicts_after_validation
from backend.services.blind_check_scheme_catalog import SchemeCatalog, catalog_response, load_catalog
from backend.services.blind_check_scheme_parse import (
    SchemeParseError,
    call_parse_model,
    parse_requirement,
    validate_items,
)
from backend.services.usage_context import UsageContext, reset_usage_context, set_usage_context

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/blind-check/scheme", tags=["Blind Check Scheme"])

# SchemeParseError.kind → 状态码；认不出的一律 502（422 与 api/blind_check.py 一样写数字，Starlette 的常量名已弃用）
_ERROR_STATUS = {
    "empty": 422,
    "timeout": status.HTTP_504_GATEWAY_TIMEOUT,
    "busy": status.HTTP_503_SERVICE_UNAVAILABLE,
    "bad_output": status.HTTP_502_BAD_GATEWAY,
    "failed": status.HTTP_502_BAD_GATEWAY,
}


def _catalog() -> SchemeCatalog:
    """检测项目录；读不到时给可读的 503（目录文件缺失属于部署问题，不让它变成 500）。"""
    try:
        return load_catalog()
    except Exception as exc:  # noqa: BLE001 — 目录读不了时所有方案接口都不可用
        logger.exception("[blind-check-scheme] 检测项目录读取失败")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="检测项目录暂时不可用，请稍后重试",
        ) from exc


def _usage_context(current_user) -> UsageContext:
    """方案解析的用量归属：按登录用户记，任务号为空（不计费、不进任务用量汇总）。"""
    return UsageContext(
        external_user_id=current_user.external_user_id,
        local_user_id=current_user.id,
        user_name=current_user.username or current_user.id,
        enterprise_name=current_user.enterprise_name,
        interior_user=bool(current_user.interior_user),
        project_id=None,
        task_id=None,
        todo_id=None,
    )


async def _ensure_within_rate_limit(endpoint: str, user_id: str) -> None:
    """解析前的按用户限频（任务 36）：超限回 429 + ``Retry-After`` + 可直接展示的文案。

    要在任何模型调用之前调（上传解析还排在落临时目录之前）。Redis 不可用时服务层放行并记日志，
    不会走到这里报错。
    """
    decision = await check_parse_rate_limit(endpoint, user_id)
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"操作过于频繁，请 {decision.retry_after} 秒后再试",
            headers={"Retry-After": str(decision.retry_after)},
        )


@router.post("/parse", response_model=SchemeParseResponse)
async def parse_scheme(body: SchemeParseRequest, current_user: CurrentUser) -> SchemeParseResponse:
    """粘贴的要求原文 → 检查项列表 + 未解析的原句。不扣积分；一条都解析不出也是正常结果。

    错误：422 要求为空、429 解析过于频繁（按用户，分钟窗 / 天窗）、502 / 503 / 504 模型调用失败或超时。
    """
    requirement_text = body.requirement_text.strip()
    if not requirement_text:
        raise HTTPException(status_code=422, detail="暗标要求不能为空")
    catalog = _catalog()
    await _ensure_within_rate_limit(PARSE, current_user.id)
    usage_token = set_usage_context(_usage_context(current_user))
    try:
        result = await parse_requirement(requirement_text, generate=call_parse_model, catalog=catalog)
    except SchemeParseError as exc:
        raise HTTPException(status_code=_ERROR_STATUS.get(exc.kind, status.HTTP_502_BAD_GATEWAY), detail=str(exc)) from exc
    finally:
        reset_usage_context(usage_token)
    return SchemeParseResponse(items=result.items, unparsed=result.unparsed, notes=result.notes)


# 上传的要求文档：收哪些扩展名，以及本接口自己的大小上限
SCHEME_DOC_EXTENSIONS = frozenset(blind_check_scheme_doc.SUPPORTED_KINDS)
# 30 MB：文本型的要求文档（两三百页的招标文件 2 MB 上下）远用不到全局的 1 GiB；扫描件 PDF 动辄几十 MB，
# 而这里不做 OCR、读了也读不出文字——超过这个大小直接拒绝，不让它进同步解析
SCHEME_DOC_MAX_BYTES = 30 * 1024 * 1024


def _validate_scheme_document(file: UploadFile) -> str:
    """上传的要求文档：扩展名（415）、大小（413），再走草稿上传同一套文件名 / 空文件 / 文件头校验。返回 docx / pdf / txt。"""
    # 插件端上传的中文名是 RFC 2047 encoded-word，浏览器直传原名不动（同任务 06）
    file.filename = documents_api._decode_rfc2047_filename(file.filename)
    kind = Path(file.filename or "").suffix.lower().lstrip(".")
    if kind not in SCHEME_DOC_EXTENSIONS:
        detail = "暂不支持 .doc（Word 97-2003 旧版格式），请用 Word 打开后另存为 .docx 再上传" if kind == "doc" else (
            f"暂不支持 {kind or '未知'} 格式，请上传 DOCX、PDF 或 TXT 文件"
        )
        raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail=detail)
    file.file.seek(0, 2)
    size = file.file.tell()
    file.file.seek(0)
    if size > SCHEME_DOC_MAX_BYTES:
        detail = f"文件过大（{size / (1024 * 1024):.1f} MB），上传要求文档最大支持 {SCHEME_DOC_MAX_BYTES // (1024 * 1024)} MB"
        if kind == "pdf":
            # 扫描件 PDF 动辄几十 MB，而扫描件本期本来就不支持：直接说清楚，省得用户压缩后重传、再被拒一次
            detail += "；扫描件 PDF 往往这么大，本期不支持扫描件，可以直接把要求文字粘贴进来"
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=detail)
    documents_api._validate_upload_file(file, allowed_extensions=SCHEME_DOC_EXTENSIONS, allowed_hint="DOCX、PDF 或 TXT")
    return kind


@asynccontextmanager
async def _spooled_upload(file: UploadFile, kind: str):
    """把上传件写进系统临时目录，退出时删掉（正常返回、出错都删）。"""
    handle, name = tempfile.mkstemp(prefix="bjt-scheme-doc-", suffix=f".{kind}")
    path = Path(name)
    try:
        with os.fdopen(handle, "wb") as target:
            while chunk := await file.read(1024 * 1024):
                target.write(chunk)
        yield path
    finally:
        path.unlink(missing_ok=True)


@router.post("/parse-document", response_model=SchemeDocumentParseResponse)
async def parse_scheme_document(
    file: UploadFile = File(...),
    current_user: CurrentUser = None,
) -> SchemeDocumentParseResponse:
    """上传的要求文档（multipart 的 ``file``，docx / pdf / txt）→ 检查项 + 未解析的原句 + 文档信息。

    不扣积分；文档不落库、不进 Celery、不做 OCR。没定位到暗标要求也是正常响应（``document.located`` 为假）。
    错误：415 扩展名不符、413 超过大小上限、400 文件名 / 空文件 / 文件头与扩展名不符（文案可直接展示）、
    422 扫描件或读不到文字、429 解析过于频繁（按用户，分钟窗 / 天窗）、502 / 503 / 504 模型调用失败或超时。
    """
    kind = _validate_scheme_document(file)
    catalog = _catalog()
    # 限频排在落临时目录、调模型之前；上面扩展名 / 大小 / 文件头没过的请求不计数
    await _ensure_within_rate_limit(PARSE_DOCUMENT, current_user.id)
    usage_token = set_usage_context(_usage_context(current_user))
    try:
        async with _spooled_upload(file, kind) as path:
            try:
                return await blind_check_scheme_doc.parse_requirement_document(
                    path, kind=kind, filename=file.filename or "", generate=call_parse_model, catalog=catalog
                )
            except blind_check_scheme_doc.SchemeDocumentError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except SchemeParseError as exc:
                raise HTTPException(status_code=_ERROR_STATUS.get(exc.kind, status.HTTP_502_BAD_GATEWAY), detail=str(exc)) from exc
    finally:
        reset_usage_context(usage_token)


@router.post("/validate", response_model=SchemeValidateResponse)
async def validate_scheme(body: SchemeValidateRequest, current_user: CurrentUser) -> SchemeValidateResponse:
    """编辑后的检查项 → 规范化后的检查项（保持相对顺序）+ 没通过的逐项错误（指回入参下标）
    + 同时生效、要求互相矛盾的检查项（任务 11；只是提示，发起检查不因此拒绝）。"""
    items, errors = validate_items(body.items, catalog=_catalog())
    conflicts = conflicts_after_validation(items, errors, total=len(body.items))
    return SchemeValidateResponse(items=items, errors=errors, conflicts=conflicts)


@router.get("/catalog", response_model=SchemeCatalogResponse)
async def get_scheme_catalog(current_user: CurrentUser) -> SchemeCatalogResponse:
    """检测项目录：分组 → 检测项（名称、别名、取值选项、默认等级、判定方式）。"""
    return catalog_response(_catalog())
