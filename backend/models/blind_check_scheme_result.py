"""暗标检查方案化流程的结果：逐项结果与违规记录（迁移 056，doc/workspace/49 §4.1、决定 1）。

方案化流程（``channel = web / plugin``）由服务端检查引擎（``services/blind_check_engine``）按方案快照逐项
判定：每个（任务 × 检测项）一行 :class:`BlindCheckItemResult`，每处违规一行 :class:`BlindCheckViolation`。
旧流程（``plugin_legacy``）的发现仍写 ``blind_check_findings``，不碰这两张表。

- 逐项结果状态：passed / failed / needs_confirmation / not_supported / not_applicable / skipped
  （常量在 ``services/blind_check_engine/types.py``；「不适用」「需人工确认」都不算通过）。
- 每个检测项最多存 ``MAX_VIOLATIONS_PER_ITEM``（5000）条违规记录：``violation_count`` 记真实总数，
  ``truncated`` 标记是否截断。
- 枚举由代码维护、不加 CHECK 约束（同 052 / 054 的取舍）。
"""

from typing import Any

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class BlindCheckItemResult(Base):
    """一个检查项在某个任务里的结论：通过 / 不通过 / 需人工确认 / 暂不支持 / 不适用 / 未设置或停用。"""

    __tablename__ = "blind_check_item_results"
    __table_args__ = (
        UniqueConstraint("task_id", "group_key", "item_key", name="uq_blind_check_item_results_task_group_item"),
    )

    task_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("blind_check_tasks.id", ondelete="CASCADE"), nullable=False
    )
    group_key: Mapped[str] = mapped_column(String(40), nullable=False)
    item_key: Mapped[str] = mapped_column(String(80), nullable=False)
    group_label: Mapped[str] = mapped_column(String(40), nullable=False, default="", server_default="")
    label: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    # 要求原文（方案快照里的 raw）
    raw: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 服务端规范化的要求机器值：字号半磅值、行距 {rule, pt | multiple}、数值 / {min, max}、开关 bool、字体 list
    expected_value: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    expected_display: Mapped[str] = mapped_column(String(500), nullable=False, default="", server_default="")
    # fatal / normal / info；official / default / user —— 沿用方案快照
    level: Mapped[str] = mapped_column(String(10), nullable=False)
    level_source: Mapped[str] = mapped_column(String(10), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    # passed / failed / needs_confirmation / not_supported / not_applicable / skipped
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    # 违规真实总数（不受每项存储上限影响）
    violation_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # 实际值概况，如「宋体 95% / 黑体 5%」
    actual_summary: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    # 覆盖说明：为什么是需人工确认 / 不适用 / 暂不支持 / 未检查
    coverage_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 违规记录是否只存了前一部分
    truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # 在方案快照里的顺序，从 1 起
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class BlindCheckViolation(Base):
    """一处违规：要求值与实际值、位置（段序号 / 字符偏移 / 来源故事 / 节）、原文摘录、等级。"""

    __tablename__ = "blind_check_violations"
    __table_args__ = (
        Index("ix_blind_check_violations_task_group_item", "task_id", "group_key", "item_key"),
        Index("ix_blind_check_violations_item_result", "item_result_id"),
    )

    task_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("blind_check_tasks.id", ondelete="CASCADE"), nullable=False
    )
    item_result_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("blind_check_item_results.id", ondelete="CASCADE"), nullable=False
    )
    # 冗余自逐项结果：按检测项直接查违规记录时不用回表
    group_key: Mapped[str] = mapped_column(String(40), nullable=False)
    item_key: Mapped[str] = mapped_column(String(80), nullable=False)
    level: Mapped[str] = mapped_column(String(10), nullable=False)
    # 正文段序号（1 起，含表格内段落）；页眉页脚、节级记录为 NULL
    paragraph_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 违规文字在段落文本里的半开区间（按码点计）；段级 / 节级记录为 NULL
    char_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    char_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # main / header-N / footer-N / textbox-N
    story: Mapped[str] = mapped_column(String(40), nullable=False, default="main", server_default="main")
    # 所属节序号，0 起（同文档模型 Section.index）
    section_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    location_label: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    # 原文摘录，截到 500 字
    excerpt: Mapped[str | None] = mapped_column(String(500), nullable=True)
    actual_value: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    actual_display: Mapped[str] = mapped_column(String(500), nullable=False, default="", server_default="")
    # 一句话说明：要求什么、实际什么
    detail: Mapped[str] = mapped_column(String(1000), nullable=False, default="", server_default="")


__all__ = ["BlindCheckItemResult", "BlindCheckViolation"]
