"""Pydantic schemas for bid draft generation tasks."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# 与内核 backend.agent.bid_draft_agent.OUTLINE_MAX_NODES 保持一致（test_bid_wizard_quality_gates 守护两处相等）
# 2026-12-09 自 120 调到 500（生成与审读的章节数上限扩到 500）
OUTLINE_MAX_NODES = 500


class OutlineNode(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    level: int = Field(default=1, ge=1, le=6)
    requirement: str | None = Field(default=None, max_length=2_000)
    article_count: int = Field(default=2, ge=1, le=8)
    text_count: int = Field(default=400, ge=100, le=3_000)


class BidDraftOptions(BaseModel):
    only_sections: list[str] | None = Field(default=None, max_length=OUTLINE_MAX_NODES)
    outline_hint: str | None = Field(default=None, max_length=2_000)
    # 图表管线：默认 mermaid（现状）；bidfig=架构/进度两类图改走服务端原语库
    # （LLM 出 JSON、确定性渲染 SVG，见 docs/标书生成-图表原语库-原型-20261018.md）
    fig_mode: Literal["mermaid", "bidfig"] | None = None


class BidDraftTaskCreate(BaseModel):
    project_id: str = Field(min_length=1, max_length=36)
    tender_document_id: str = Field(min_length=1, max_length=36)
    outline: list[OutlineNode] | None = Field(default=None, max_length=OUTLINE_MAX_NODES)
    analysis: dict[str, Any] | None = None
    options: BidDraftOptions | None = None


class BidDraftTaskResponse(BaseModel):
    id: str
    project_id: str
    tender_document_id: str | None
    status: str
    phase: str | None
    analysis_result: dict[str, Any] | None
    outline: list[Any] | None
    generation_options: dict[str, Any] | None
    summary: dict[str, Any] | None
    continue_of: str | None
    error_message: str | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BidDraftSectionResponse(BaseModel):
    node_id: str
    title: str
    status: str
    word_count: int | None
    attempts: int
    error_message: str | None

    model_config = ConfigDict(from_attributes=True)


class BidDraftSectionContentResponse(BaseModel):
    node_id: str
    title: str
    status: str
    content: str | None
    word_count: int | None


class BidDraftAssembledResponse(BaseModel):
    task_id: str
    status: str
    content: str | None
    word_count: int | None
    section_total: int
    section_generated: int
    section_failed: int
