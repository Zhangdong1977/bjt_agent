"""Pydantic schemas for blind-mark compliance checks."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.schemas.blind_check_scheme import SchemeBilling


class VstoToolSessionCreate(BaseModel):
    client_instance_id: str | None = Field(default=None, max_length=255)
    document_name: str | None = Field(default=None, max_length=500)
    document_key: str | None = Field(default=None, max_length=500)
    document_revision: str | None = Field(default=None, max_length=255)
    snapshot_id: str | None = Field(default=None, max_length=36)


class VstoToolSessionResponse(BaseModel):
    id: str
    status: str
    document_name: str | None
    document_revision: str | None
    snapshot_id: str | None
    expires_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BlindCheckScope(BaseModel):
    mode: Literal["whole_document"] = "whole_document"
    confirmed: bool = False

    @model_validator(mode="after")
    def _validate_scope(self) -> "BlindCheckScope":
        if not self.confirmed:
            raise ValueError("检查整个 Word 文档前必须由用户确认检查范围")
        return self


class BlindCheckTaskCreate(BaseModel):
    tool_session_id: str = Field(min_length=1, max_length=36)
    requirement_text: str = Field(min_length=1, max_length=50_000)
    document_name: str | None = Field(default=None, max_length=500)
    document_key: str | None = Field(default=None, max_length=500)
    document_revision: str | None = Field(default=None, max_length=255)
    scope: BlindCheckScope | None = None


class BlindCheckTaskResponse(BaseModel):
    id: str
    # 仅旧流程有值；方案化流程（web / 插件新流程）没有工具会话，为 None（迁移 054）。
    tool_session_id: str | None
    # 可以是空串：方案化流程没有粘贴原文（官方方案）时落库为 ""，粘贴 / 上传要求的存原文。
    # 只有旧创建接口的入参（BlindCheckTaskCreate）要求非空。
    requirement_text: str
    document_name: str | None
    document_revision: str | None
    snapshot_id: str | None
    scope: BlindCheckScope | None
    status: str
    celery_task_id: str | None
    summary: dict[str, Any] | None
    error_message: str | None
    # 取消原因（批次一 1.1）：user / session_closed / snapshot_stale / document_switched；
    # 历史行与未取消的任务为 None。前端据此区分「你取消了」与「因文档变化中止，本次不扣点」。
    cancel_reason: str | None = None
    # ---- 方案化流程字段（迁移 054；旧流程行为不变，缺省值即旧流程）----
    # 任务来源：plugin_legacy=旧流程 / plugin=插件新流程 / web=web 端。枚举在 models/blind_check_task.py。
    channel: str = "plugin_legacy"
    scheme_id: str | None = None
    scheme_name: str | None = None
    document_id: str | None = None
    annotated_generated_at: datetime | None = None
    # 这次检查怎么计费：方案快照里的计费标记（任务 35）。free = 发起时没做余额预检、结算不落流水；
    # paid = 照旧。旧流程与任务 35 之前发起的快照为 None。
    billing: SchemeBilling | None = None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BlindCheckFindingResponse(BaseModel):
    id: str
    task_id: str
    category: str
    severity: str
    verdict: str
    title: str
    description: str
    evidence_text: str | None
    page_number: int | None
    paragraph_index: int | None
    location: dict[str, Any] | None
    rule_reference: str | None
    evidences: list[dict[str, Any]] | None = None
    rule_references: list[str] | None = None
    confidence: float | None

    model_config = ConfigDict(from_attributes=True)


class BlindCheckResultsResponse(BaseModel):
    task_id: str
    status: str
    summary: dict[str, Any] | None
    findings: list[BlindCheckFindingResponse]


# ============================================================
# 方案化流程的报告（任务 07）：逐项结果 + 违规记录。口径见 services/blind_check_engine
# ============================================================

# 逐项结果的状态：passed 通过 / failed 不通过 / needs_confirmation 需人工确认 / not_supported 暂不支持 /
# not_applicable 不适用（文档里没有这类对象）/ skipped 未设置或停用。「不适用」「需人工确认」都不算通过。
BlindCheckItemStatus = Literal["passed", "failed", "needs_confirmation", "not_supported", "not_applicable", "skipped"]


class BlindCheckViolationResponse(BaseModel):
    """一处违规记录：要求值见所属逐项结果，这里给实际值、位置、原文摘录、等级。"""

    id: str
    item_result_id: str
    group_key: str
    item_key: str
    level: str
    # 正文段序号（1 起，含表格内段落）；页眉页脚、节级记录为 None
    paragraph_index: int | None = None
    # 违规文字在段落文本里的半开区间（按码点计）；段级 / 节级记录为 None
    char_start: int | None = None
    char_end: int | None = None
    # main=正文 / header-N=页眉 / footer-N=页脚 / textbox-N=文本框
    story: str
    # 所属节序号，0 起；不在节里为 None
    section_index: int | None = None
    location_label: str
    excerpt: str | None = None
    actual_value: Any = None
    actual_display: str
    detail: str

    model_config = ConfigDict(from_attributes=True)


class BlindCheckItemResultResponse(BaseModel):
    """一个检查项的结论（落库的逐项结果）+ 报告里带出的前 N 条违规记录。"""

    id: str
    task_id: str
    group_key: str
    item_key: str
    group_label: str
    label: str
    raw: str | None = None
    # 要求的机器值与规范写法（服务端规范化）
    expected_value: Any = None
    expected_display: str
    level: str
    level_source: str
    enabled: bool
    status: BlindCheckItemStatus
    # 违规真实总数（不受每项 5000 条存储上限影响）
    violation_count: int
    actual_summary: str | None = None
    coverage_note: str | None = None
    # 违规记录是否只存了前一部分
    truncated: bool
    sort_order: int
    violations: list[BlindCheckViolationResponse] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class BlindCheckReportGroup(BaseModel):
    """报告里的一个分组（8 个分组按目录顺序都给，没有检查项的也给空壳）。"""

    group_key: str
    group_label: str
    item_count: int
    # 本组违规真实总数（各检查项之和）
    violation_count: int
    by_status: dict[str, int]
    items: list[BlindCheckItemResultResponse]


class BlindCheckReportSummary(BaseModel):
    """计数：与 task.summary 同口径。"""

    total_violations: int
    # fatal / normal / info 各多少处违规
    by_level: dict[str, int]
    # 各状态的检查项数（六个状态都给）
    by_status: dict[str, int]


class BlindCheckReportResponse(BaseModel):
    """方案化流程的检查报告。旧流程任务、还没跑完的任务没有逐项结果：分组为空、计数为 0。"""

    task_id: str
    status: str
    summary: BlindCheckReportSummary
    groups: list[BlindCheckReportGroup]


class BlindCheckViolationPage(BaseModel):
    """某个检测项（或某个等级）的违规记录，分页。"""

    total: int
    offset: int
    limit: int
    items: list[BlindCheckViolationResponse]


# ============================================================
# 历史列表（任务 21）：当前用户的暗标检查任务，分页。前端对应类型在 frontend/src/api/blindCheck.ts
# ============================================================


class BlindCheckTaskListItem(BaseModel):
    """历史列表里的一条暗标检查任务：任务表上与列表有关的列，加两个汇总值。"""

    id: str
    document_name: str | None
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None
    # 方案名称；旧流程任务没有方案，为 None（页面显示占位）
    scheme_name: str | None
    # 任务来源：plugin_legacy=旧流程 / plugin=插件新流程 / web=web 端
    channel: str
    status: str
    # 问题数量 = 各检测项 violation_count 之和，与报告页「问题数量」同一口径（含被截断未落库的部分）。
    # None = 还没有逐项结果：旧流程任务（发现写在 blind_check_findings），或方案化任务尚未跑完、没有留下结果。
    violation_total: int | None
    # 能否下载批注文档：检查已完成且问题数量大于 0（与报告页「下载批注文档」按钮可点是同一个判据）。
    # 原文件归档下线后下载接口会回 410，列表不预先判断。
    has_annotated: bool


class BlindCheckTaskListResponse(BaseModel):
    """``GET /blind-check/tasks`` 的返回：只含当前用户的任务，按创建时间倒序。"""

    total: int
    offset: int
    limit: int
    items: list[BlindCheckTaskListItem]


class VstoToolResultRequest(BaseModel):
    tool_session_id: str = Field(min_length=1, max_length=36)
    call_id: str = Field(min_length=1, max_length=36)
    success: bool
    data: dict[str, Any] | None = None
    # Deterministic checks return compact violation lists, but large documents
    # may still produce a bounded evidence payload.  Keep this aligned with
    # the broker's 256 KiB JSON envelope instead of truncating valid results at
    # an unrelated 200k-character limit.
    content: str | None = Field(default=None, max_length=256_000)
    error: str | None = Field(default=None, max_length=2_000)
    snapshot_id: str | None = Field(default=None, max_length=36)


class VstoToolProgressRequest(BaseModel):
    """Heartbeat relayed by the page while VSTO is still scanning (ADR-0003)."""

    tool_session_id: str = Field(min_length=1, max_length=36)
    call_id: str = Field(min_length=1, max_length=36)
    checked_count: int | None = Field(default=None, ge=0, le=100_000_000)
    cursor: int | None = Field(default=None, ge=0, le=100_000_000)
    total: int | None = Field(default=None, ge=0, le=100_000_000)
