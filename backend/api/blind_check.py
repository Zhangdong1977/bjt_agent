"""Blind-mark compliance check task APIs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import AsyncGenerator, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from sqlalchemy import func, select

from backend.api.deps import CurrentUser, DBSession
from backend.api.documents import (
    BLIND_CHECK_DOC_SOURCE,
    BLIND_CHECK_DOC_STATUS,
    BLIND_CHECK_DOC_TYPE,
)
from backend.models import (
    BlindCheckFinding,
    BlindCheckItemResult,
    BlindCheckTask,
    Document,
    VstoToolCall,
    VstoToolSession,
)
from backend.models.blind_check_task import BILLING_FREE
from backend.schemas.blind_check import (
    BlindCheckFindingResponse,
    BlindCheckItemResultResponse,
    BlindCheckReportResponse,
    BlindCheckResultsResponse,
    BlindCheckTaskCreate,
    BlindCheckTaskListItem,
    BlindCheckTaskListResponse,
    BlindCheckTaskResponse,
    BlindCheckViolationPage,
    BlindCheckViolationResponse,
)
from backend.schemas.blind_check_scheme import (
    SCHEME_LEVEL,
    SCHEME_SOURCE,
    CheckItem,
    CheckItemInput,
    SchemeBilling,
    SchemeSnapshot,
    SchemeStartRequest,
)
from backend.services.blind_check_cancel import USER, USER_CANCELLED_MESSAGE
from backend.services.blind_check_catalog import (
    GROUP_LABELS,
    classify_support_mode,
    load_schema,
    scheme_billing_mode,
    schema_specs,
)
from backend.services.blind_check_values import FieldSpec, normalize_requirement
from backend.services.blind_check_engine import report as engine_report
from backend.services.sse_service import sse_manager
from backend.utils.time_utils import utc_now

router = APIRouter(prefix="/blind-check", tags=["Blind Check"])

# 进行中的检查：同一文档同时只允许一个（旧创建接口同口径；claim 与重启清理也认这三种状态）
IN_PROGRESS_STATUSES = ("created", "waiting_for_document", "running")
# blind_check_tasks.scheme_id 的列宽是 36，而入参 SchemeStartRequest.official_scheme_id 的上限是 40：
# 超出列宽的值在这里拦下，而不是等 flush 时报 500
_SCHEME_ID_MAX_LENGTH = 36
# 报告里每个检查项带出的违规记录条数上限（其余用 /violations 分页取）
_REPORT_VIOLATIONS_LIMIT_MAX = 100
_VIOLATION_PAGE_LIMIT_MAX = 500
# 历史列表每页条数上限（页面按这个数分批取）
_TASK_LIST_LIMIT_MAX = 100


async def _owned_session(session_id: str, current_user, db: DBSession) -> VstoToolSession:
    session = (
        await db.execute(select(VstoToolSession).where(VstoToolSession.id == session_id))
    ).scalar_one_or_none()
    now = utc_now()
    if (
        session is None
        or session.user_id != current_user.id
        or session.status != "active"
        or session.expires_at <= now
    ):
        raise HTTPException(status_code=404, detail="VSTO 工具会话不存在或已失效，请重新打开检查页面")
    return session


async def _owned_task(task_id: str, current_user, db: DBSession) -> BlindCheckTask:
    task = (
        await db.execute(select(BlindCheckTask).where(BlindCheckTask.id == task_id))
    ).scalar_one_or_none()
    if task is None or task.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="暗标检查任务不存在或无权访问")
    return task


@router.post("/tasks", response_model=BlindCheckTaskResponse, status_code=status.HTTP_201_CREATED)
async def create_task(
    body: BlindCheckTaskCreate,
    db: DBSession,
    current_user: CurrentUser,
) -> BlindCheckTask:
    """Create and enqueue one blind-mark check."""
    session = await _owned_session(body.tool_session_id, current_user, db)
    requirement_text = body.requirement_text.strip()
    if not requirement_text:
        raise HTTPException(status_code=422, detail="暗标要求不能为空")
    if not session.document_key or not session.document_revision or not session.snapshot_id:
        raise HTTPException(status_code=409, detail="工具会话尚未绑定 Word 文档，请在插件页面重新连接")
    if body.document_key and body.document_key != session.document_key:
        raise HTTPException(status_code=409, detail="Word 文档已切换，请刷新页面后重新提交")
    if body.document_revision and body.document_revision != session.document_revision:
        raise HTTPException(status_code=409, detail="Word 文档已修改，请重新建立检查任务")
    # 同一用户对同一份文档只允许一个进行中的检查：并行任务会在同一个 Word 串行
    # 队列里互相拖累，把彼此的工具调用全部拖到超时（2026-09-17 生产实证）。
    active = (
        await db.execute(
            select(BlindCheckTask)
            .where(
                BlindCheckTask.user_id == current_user.id,
                BlindCheckTask.document_key == session.document_key,
                BlindCheckTask.status.in_(["created", "waiting_for_document", "running"]),
            )
            .order_by(BlindCheckTask.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if active is not None:
        raise HTTPException(
            status_code=409,
            detail=f"这份文档已有一个暗标检查正在进行（{active.id[:8]}），请等待其完成或先取消后再提交",
        )

    from backend.services.task_lifecycle import (
        add_task_dispatch,
        authorize_billable_task_start,
        dispatch_task_outbox,
    )

    sales_config = await authorize_billable_task_start(
        db, user_id=current_user.id, operation_name="暗标检查"
    )
    from backend.services.sales import multiplier_for_task, ocr_multiplier_for_task
    now = utc_now()
    task = BlindCheckTask(
        user_id=current_user.id,
        tool_session_id=session.id,
        requirement_text=requirement_text,
        document_name=session.document_name or body.document_name,
        document_key=session.document_key,
        document_revision=session.document_revision,
        snapshot_id=session.snapshot_id,
        scope=body.scope.model_dump(mode="json") if body.scope is not None else None,
        status="waiting_for_document",
        billing_multiplier=multiplier_for_task(sales_config, "blind_check"),
        ocr_billing_multiplier=ocr_multiplier_for_task(sales_config),
        billing_status="pending",
    )
    session.last_seen_at = now
    db.add(task)
    await db.flush()
    outbox = add_task_dispatch(db, task_kind="blind_check", task_id=task.id)
    await db.flush()
    task.celery_task_id = outbox.celery_task_id
    await db.commit()
    await db.refresh(task)
    await dispatch_task_outbox(outbox.id)
    return task


# ============================================================
# 方案化流程（web 端，任务 06）：用确认过的检查项发起检查
# 数据约定见 schemas/blind_check_scheme.py 与 49 号文档 §4.8
# ============================================================


def _catalog_from_schema(schema: dict) -> dict[tuple[str, str], tuple[FieldSpec, str, str, str]]:
    """检测项目录（纯函数）：``{(group_key, item_key): (取值定义, 检测项中文名, 分组中文名, 判定方式)}``。

    判定方式与目录接口（``GET /blind-check/scheme/catalog`` 的 ``support_mode``）出自同一个函数
    （``classify_support_mode``）：页面上的「本次检查免费」与服务端的余额预检看的是同一个值。
    """
    specs = schema_specs(schema)
    catalog: dict[tuple[str, str], tuple[FieldSpec, str, str, str]] = {}
    for group_key, section in schema["rule_schema"].items():
        group_label = section.get("label") or GROUP_LABELS.get(group_key, "")
        for field in section["fields"]:
            identity = (group_key, field["key"])
            catalog[identity] = (specs[identity], field.get("label") or "", group_label, classify_support_mode(field["key"]))
    return catalog


def _load_catalog() -> dict[tuple[str, str], tuple[FieldSpec, str, str, str]]:
    """发起时用的检测项目录。

    数据源是检测项目录的默认路径（``docs/blind_check_rules/catalog/platform_rule_schema.json``，
    任务 34 起不再读旧数据目录）。每次发起现读：文件不大，进程内缓存会让目录改版后不刷新。
    目录读不出来（文件缺失、写坏）是服务端的问题：给一句可读的 503，而不是 500。
    """
    try:
        return _catalog_from_schema(load_schema())
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="检测项目录暂不可用，请稍后重试",
        ) from exc


def _normalize_items(
    items: list[CheckItemInput], catalog: dict[tuple[str, str], tuple[FieldSpec, str, str, str]]
) -> list[CheckItem]:
    """把客户端提交的检查项（只有 ``raw``）按检测项目录重新规范化成 ``CheckItem``。

    机器值 ``value`` / 展示串 ``display`` 只认服务端算出来的，页面带来的（就算有）不收。
    任何一项出不了完整形态就整单拒绝，错误文案指出是第几项——方案快照是要拿去判定的依据，
    不带病落库。
    """
    normalized: list[CheckItem] = []
    seen: dict[tuple[str, str], int] = {}
    for index, item in enumerate(items, start=1):
        key = (item.group_key, item.item_key)
        entry = catalog.get(key)
        if entry is None:
            raise HTTPException(
                status_code=422,
                detail=f"第 {index} 项（{item.group_key}.{item.item_key}）不在检测项目录里，请删除后再发起",
            )
        spec, label, group_label, _support_mode = entry
        name = f"第 {index} 项「{group_label}·{label}」"
        if key in seen:
            raise HTTPException(
                status_code=422,
                detail=f"{name}与第 {seen[key]} 项是同一个检测项，请合并或删除其一",
            )
        seen[key] = index
        result = normalize_requirement(spec, item.raw)
        if not result.ok:
            reason = result.error or "请修改要求后再发起"
            raise HTTPException(status_code=422, detail=f"{name}的要求无法识别：{reason}")
        try:
            # 机器值要能原样进 JSON 列：超出浮点范围的数值（几百位的「页数」）在这里被拦下
            json.dumps(result.value, ensure_ascii=False, allow_nan=False)
            normalized.append(
                CheckItem(
                    group_key=item.group_key,
                    item_key=item.item_key,
                    group_label=group_label,
                    label=label,
                    raw=item.raw,
                    # 补充说明只给人看，不参与规范化：原样进快照
                    note=item.note,
                    value=result.value,
                    display=result.display,
                    inherit_from=list(result.inherit_from) if result.inherit_from else None,
                    # 规范化时不阻塞的提示（单位换算过、裸数字按什么理解）
                    warnings=list(result.warnings),
                    # 检查项不分等级：官方方案 / 粘贴 / 上传来的每一条都是废标项，客户端不带等级
                    level=SCHEME_LEVEL,
                    level_source=SCHEME_SOURCE,
                    enabled=item.enabled,
                    source=item.source,
                )
            )
        except (ValueError, ValidationError) as exc:
            # ValidationError：规范化后的展示串等超出 CheckItem 的字段上限
            raise HTTPException(
                status_code=422,
                detail=f"{name}的要求过长或超出可处理的范围，请精简后再发起",
            ) from exc
    return normalized


def _scheme_billing(items: list[CheckItem], catalog: dict[tuple[str, str], tuple[FieldSpec, str, str, str]]) -> SchemeBilling:
    """这次检查怎么计费（任务 35，决定 8 / 9）：只看**启用**的检查项，依据是它们在目录里的判定方式。

    启用的检查项全是 deterministic / heuristic / layout（读 docx 就能判、不调模型不调 OCR）→ ``free``；
    含 semantic / image → ``paid``。判定方式缺失或不认识按 ``paid``（``scheme_billing_mode``）。
    停用的检查项不参与——它们不会被检查。
    """
    modes = (catalog[(item.group_key, item.item_key)][3] for item in items if item.enabled)
    return SchemeBilling(mode=scheme_billing_mode(modes))


async def _scheme_document(db: DBSession, *, document_id, current_user) -> Document:
    """发起检查用的待检文档：必须是当前用户通过 ``POST /documents/blind-check`` 上传、文件仍在的那一份。"""
    document = (
        await db.execute(select(Document).where(Document.id == str(document_id)))
    ).scalar_one_or_none()
    # 不是自己的与不存在的同一句：不泄露别人的文档 id 是否存在
    if document is None or document.owner_user_id != current_user.id:
        raise HTTPException(status_code=404, detail="待检文档不存在或无权访问，请重新上传")
    if (
        document.doc_type != BLIND_CHECK_DOC_TYPE
        or document.source != BLIND_CHECK_DOC_SOURCE
        or document.status != BLIND_CHECK_DOC_STATUS
    ):
        raise HTTPException(
            status_code=422,
            detail="该文档不是暗标检查的待检文档（或上传未成功），请重新上传",
        )
    # 留痕行（上传被拒）的 file_path 是标记值、真实上传件的文件可能已被清理：都当作文件不在
    if not Path(document.file_path).is_file():
        raise HTTPException(status_code=422, detail="待检文档文件已不存在，请重新上传")
    return document


@router.post(
    "/scheme/tasks",
    response_model=BlindCheckTaskResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_scheme_task(
    body: SchemeStartRequest,
    db: DBSession,
    current_user: CurrentUser,
) -> BlindCheckTask:
    """用确认过的检查项发起一次暗标检查（方案化流程 · web 端与插件新流程）。

    与旧创建接口 ``POST /blind-check/tasks`` 同一个任务类型、同一条派发通道（outbox →
    ``run_blind_check``）、同一套结算；区别只在：没有工具会话，待检文档是
    ``POST /documents/blind-check`` 上传的 docx，检查项按 ``raw`` 在服务端重新规范化后
    落成方案快照。``channel`` 取自入参（任务 23）：web 端缺省 ``web``，插件面板导出副本上传后发起时传
    ``plugin``；两者都走服务端检查引擎，旧流程的 ``plugin_legacy`` 不能从这里传入（422）。

    计费（任务 35，决定 8 / 9）：按启用的检查项的目录判定方式落定快照的 ``billing``——全是免费用量的
    检查项时 ``{"mode": "free"}``，不做余额预检（零余额也能发起），只保留账号级并发限制；
    否则 ``{"mode": "paid"}``，与旧创建接口同一套余额预检。响应带同一个 ``billing``。

    错误码：404 文档不存在或不是当前用户的；422 文档不是暗标上传件 / 方案名为空 /
    没有启用的检查项 / 某一项规范化失败（文案指出第几项）；409 同一文档已有进行中的检查，
    或账号已有未结算的 AI 任务；402 余额不足（只对 ``paid`` 的方案）；503 检测项目录读不出来。
    """
    document = await _scheme_document(db, document_id=body.document_id, current_user=current_user)

    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="方案名称不能为空")
    if body.official_scheme_id is not None and len(body.official_scheme_id) > _SCHEME_ID_MAX_LENGTH:
        raise HTTPException(status_code=422, detail="官方方案 ID 过长")
    if not any(item.enabled for item in body.items):
        raise HTTPException(status_code=422, detail="至少启用一个检查项才能发起检查")

    catalog = _load_catalog()
    items = _normalize_items(body.items, catalog)
    billing = _scheme_billing(items, catalog)
    snapshot = SchemeSnapshot(
        name=name,
        source_kind=body.source_kind,
        official_scheme_id=body.official_scheme_id,
        # 粘贴 / 上传要求：用户确认时所依据的原文；官方方案没有原文，存 None
        requirement_text=body.requirement_text,
        items=items,
        # 计费标记发起时落定：预检走哪条路、结算落不落流水都只认它
        billing=billing,
    )

    from backend.services.task_lifecycle import (
        add_task_dispatch,
        authorize_billable_task_start,
        authorize_free_task_start,
        dispatch_task_outbox,
    )

    # 预检（任务 35）：全免费的方案走 authorize_free_task_start——不比余额，但钱包行照锁、账号级并发
    # 闸门照过；其余方案与旧创建接口同一个函数（不另写计费）。两条路都返回销售配置。
    if billing.mode == BILLING_FREE:
        sales_config = await authorize_free_task_start(db, user_id=current_user.id)
    else:
        sales_config = await authorize_billable_task_start(
            db, user_id=current_user.id, operation_name="暗标检查"
        )
    # 同一文档只允许一个进行中的检查。放在预检之后：两个授权函数都会锁住钱包行，同一用户的
    # 并发提交在这里排成串，后到的请求（默认隔离级别 READ COMMITTED 下）看得到先到的那条
    # 已提交的任务——先查后锁的话两次都会放行。
    active = (
        await db.execute(
            select(BlindCheckTask)
            .where(
                BlindCheckTask.document_id == str(body.document_id),
                BlindCheckTask.status.in_(IN_PROGRESS_STATUSES),
            )
            .order_by(BlindCheckTask.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if active is not None:
        raise HTTPException(
            status_code=409,
            detail=f"这份文档已有一个暗标检查正在进行（{active.id[:8]}），请等待其完成或先取消后再提交",
        )

    from backend.services.sales import multiplier_for_task, ocr_multiplier_for_task

    task = BlindCheckTask(
        user_id=current_user.id,
        # 任务来源只认入参里的 web / plugin（旧流程 plugin_legacy 进不来，见 SchemeStartRequest.channel）
        channel=body.channel,
        # 方案化流程没有工具会话
        tool_session_id=None,
        # 列非空：没有粘贴原文（官方方案）时存空串，有就存原文
        requirement_text=body.requirement_text or "",
        document_name=document.original_filename,
        scheme_id=body.official_scheme_id,
        scheme_name=snapshot.name,
        scheme_snapshot=snapshot.model_dump(mode="json"),
        document_id=str(body.document_id),
        # 文档已上传，不需要等插件：初始状态就是 created（claim 认 created / waiting_for_document）
        status="created",
        billing_multiplier=multiplier_for_task(sales_config, "blind_check"),
        ocr_billing_multiplier=ocr_multiplier_for_task(sales_config),
        billing_status="pending",
    )
    db.add(task)
    await db.flush()
    outbox = add_task_dispatch(db, task_kind="blind_check", task_id=task.id)
    await db.flush()
    task.celery_task_id = outbox.celery_task_id
    await db.commit()
    await db.refresh(task)
    await dispatch_task_outbox(outbox.id)
    return task


# ============================================================
# 历史列表（任务 21）：当前用户的暗标检查任务，分页
# ============================================================


@router.get("/tasks", response_model=BlindCheckTaskListResponse)
async def list_tasks(
    db: DBSession,
    current_user: CurrentUser,
    offset: int = Query(default=0, ge=0, description="跳过多少条"),
    limit: int = Query(default=20, ge=1, le=_TASK_LIST_LIMIT_MAX, description="每页条数"),
) -> BlindCheckTaskListResponse:
    """当前用户的暗标检查任务列表（「历史标书」页用）：按创建时间倒序分页，web 端与插件发起的任务都在。

    每条带两个汇总值。``violation_total`` 是问题数量，口径与报告页一致——各检测项 ``violation_count`` 之和
    （整页用一条按任务分组的聚合查询取，不逐条任务再查报告）；没有逐项结果的任务为 ``null``：旧流程任务，
    或方案化任务还没跑完。``has_annotated`` 是「检查完成且问题数量大于 0」，页面据此决定能否下载批注文档。
    只返回当前用户的任务，别人的任务不会出现在列表里。
    """
    owned = BlindCheckTask.user_id == current_user.id
    total = (
        await db.execute(select(func.count()).select_from(BlindCheckTask).where(owned))
    ).scalar_one()
    tasks = (
        await db.execute(
            select(BlindCheckTask)
            .where(owned)
            # 同一时刻创建的按 id 兜底，翻页时次序稳定
            .order_by(BlindCheckTask.created_at.desc(), BlindCheckTask.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()
    totals: dict[str, int] = {}
    if tasks:
        rows = await db.execute(
            select(BlindCheckItemResult.task_id, func.sum(BlindCheckItemResult.violation_count))
            .where(BlindCheckItemResult.task_id.in_([task.id for task in tasks]))
            .group_by(BlindCheckItemResult.task_id)
        )
        totals = {str(task_id): int(value or 0) for task_id, value in rows.all()}
    items = []
    for task in tasks:
        violation_total = totals.get(str(task.id))
        items.append(
            BlindCheckTaskListItem(
                id=task.id,
                document_name=task.document_name,
                created_at=task.created_at,
                started_at=task.started_at,
                completed_at=task.completed_at,
                scheme_name=task.scheme_name,
                channel=task.channel,
                status=task.status,
                violation_total=violation_total,
                has_annotated=task.status == "completed" and (violation_total or 0) > 0,
            )
        )
    return BlindCheckTaskListResponse(total=int(total or 0), offset=offset, limit=limit, items=items)


@router.get("/tasks/{task_id}", response_model=BlindCheckTaskResponse)
async def get_task(task_id: str, db: DBSession, current_user: CurrentUser) -> BlindCheckTask:
    return await _owned_task(task_id, current_user, db)


@router.get("/tasks/{task_id}/results", response_model=BlindCheckResultsResponse)
async def get_results(
    task_id: str, db: DBSession, current_user: CurrentUser
) -> BlindCheckResultsResponse:
    task = await _owned_task(task_id, current_user, db)
    findings = (
        await db.execute(
            select(BlindCheckFinding)
            .where(BlindCheckFinding.task_id == task.id)
            .order_by(BlindCheckFinding.created_at.asc())
        )
    ).scalars().all()
    return BlindCheckResultsResponse(
        task_id=task.id,
        status=task.status,
        summary=task.summary,
        findings=[BlindCheckFindingResponse.model_validate(item) for item in findings],
    )


# ============================================================
# 方案化流程的报告（任务 07）：逐项结果 + 违规记录。旧流程的 findings 仍走上面的 /results
# ============================================================


@router.get("/tasks/{task_id}/report", response_model=BlindCheckReportResponse)
async def get_report(
    task_id: str,
    db: DBSession,
    current_user: CurrentUser,
    limit: int = Query(default=10, ge=1, le=_REPORT_VIOLATIONS_LIMIT_MAX, description="每个检查项带出的违规记录条数"),
) -> BlindCheckReportResponse:
    """方案化流程的检查报告：按 8 个分组给逐项结果，每项带前 ``limit`` 条违规记录（默认 10）。

    ``summary`` 与 ``task.summary`` 同口径（真实违规总数、按等级、各状态的检查项数）。旧流程任务与还没跑完的
    任务没有逐项结果：分组为空壳、计数为 0。
    """
    task = await _owned_task(task_id, current_user, db)
    item_rows = (await db.execute(engine_report.item_results_query(task.id))).scalars().all()
    violation_rows = (await db.execute(engine_report.report_violations_query(task.id, limit))).scalars().all()
    payload = engine_report.build_report(task.id, task.status, item_rows, violation_rows)
    groups = []
    for group in payload["groups"]:
        items = []
        for entry in group["items"]:
            item = BlindCheckItemResultResponse.model_validate(entry["item"])
            item.violations = [BlindCheckViolationResponse.model_validate(row) for row in entry["violations"]]
            items.append(item)
        groups.append({**{key: value for key, value in group.items() if key != "items"}, "items": items})
    return BlindCheckReportResponse(
        task_id=payload["task_id"], status=payload["status"], summary=payload["summary"], groups=groups
    )


@router.get("/tasks/{task_id}/violations", response_model=BlindCheckViolationPage)
async def get_violations(
    task_id: str,
    db: DBSession,
    current_user: CurrentUser,
    group_key: str | None = Query(default=None, max_length=40),
    item_key: str | None = Query(default=None, max_length=80),
    level: Literal["fatal", "normal", "info"] | None = Query(default=None),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=_VIOLATION_PAGE_LIMIT_MAX),
) -> BlindCheckViolationPage:
    """分页加载违规记录：按检测项（``group_key`` + ``item_key``）或等级筛，按文档位置排。"""
    task = await _owned_task(task_id, current_user, db)
    filters = {"group_key": group_key, "item_key": item_key, "level": level}
    total = (await db.execute(engine_report.violations_count_query(task.id, **filters))).scalar_one()
    rows = (
        await db.execute(engine_report.violations_page_query(task.id, offset=offset, limit=limit, **filters))
    ).scalars().all()
    return BlindCheckViolationPage(
        total=int(total or 0), offset=offset, limit=limit,
        items=[BlindCheckViolationResponse.model_validate(row) for row in rows],
    )


@router.post("/tasks/{task_id}/cancel", response_model=BlindCheckTaskResponse)
async def cancel_task(task_id: str, db: DBSession, current_user: CurrentUser) -> BlindCheckTask:
    task = await _owned_task(task_id, current_user, db)
    if task.status in {"completed", "failed", "cancelled"}:
        return task
    from backend.services.task_lifecycle import (
        cancel_pending_dispatch,
        enqueue_billing_settlement,
        finalize_task_usage,
    )

    cancelled_before_dispatch = await cancel_pending_dispatch(
        db, task_kind="blind_check", task_id=task_id
    )
    if task.celery_task_id and not cancelled_before_dispatch:
        try:
            from backend.celery_app import celery_app

            celery_app.control.revoke(task.celery_task_id, terminate=False)
        except Exception:
            # The durable status/cancel flag below is authoritative; revoke is
            # only a best-effort optimization.
            pass
    pending_calls = (
        await db.execute(
            select(VstoToolCall).where(
                VstoToolCall.task_id == task.id,
                VstoToolCall.status == "pending",
            )
        )
    ).scalars().all()
    now = utc_now()
    for call in pending_calls:
        call.status = "failed"
        call.error_message = "暗标检查任务已取消"
        call.result = {
            "success": False,
            "data": {},
            "content": "",
            "error": call.error_message,
        }
        call.answered_at = now
    try:
        from backend.tasks.blind_check_tasks import set_blind_check_cancelled

        set_blind_check_cancelled(task.id)
    except Exception:
        if task.celery_task_id and not cancelled_before_dispatch:
            from backend.celery_app import celery_app

            celery_app.control.revoke(task.celery_task_id, terminate=True)
    task.status = "cancelled"
    # 用户主动点「取消检查」：原因 user，照常计费（此前所有取消都是这一句，无法区分）。
    task.cancel_reason = USER
    task.error_message = USER_CANCELLED_MESSAGE
    task.completed_at = now
    task.billing_status = "pending"
    if cancelled_before_dispatch:
        task.usage_finalized_at = now
    await db.commit()
    try:
        from backend.services.vsto_tool_broker import discard_tool_result, publish_tool_result

        for call in pending_calls:
            discard_tool_result(call.call_id)
            publish_tool_result(call.call_id, call.result)
    except Exception:
        # The durable call status is enough for the broker's DB polling path;
        # Redis publication is only a latency optimization.
        pass
    await db.refresh(task)
    try:
        # 让页面把“停止当前 Word 操作”转给插件：串行队列里还在算的扫描立即释放。
        from backend.tasks.blind_check_tasks import _publish

        for call in pending_calls:
            _publish(
                task.id,
                "vsto_tool_cancel",
                {
                    "call_id": call.call_id,
                    "tool": call.tool_name,
                    "tool_session_id": call.session_id,
                    "reason": "task_cancelled",
                },
            )
    except Exception:
        pass
    if cancelled_before_dispatch:
        await finalize_task_usage("blind_check", task_id)
    else:
        from backend.config import get_settings

        enqueue_billing_settlement(
            "blind_check",
            task_id,
            countdown=get_settings().billing_orphan_finalize_grace_seconds,
        )
    return task


@router.get("/tasks/{task_id}/stream")
async def stream_task_events(
    task_id: str,
    request: Request,
    db: DBSession,
    current_user: CurrentUser,
):
    """Stream task progress; frontend uses fetch so Authorization is retained."""
    await _owned_task(task_id, current_user, db)
    last_event_id = request.headers.get("Last-Event-ID")

    async def generator() -> AsyncGenerator[str, None]:
        async for event in sse_manager.connect(task_id, last_event_id):
            yield event

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
