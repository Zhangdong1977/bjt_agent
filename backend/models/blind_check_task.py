"""Blind-mark compliance check task model."""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base

if TYPE_CHECKING:
    from .user import User
    from .vsto_tool_session import VstoToolSession
    from .blind_check_finding import BlindCheckFinding

# 任务来源（迁移 054，2026-12-17 暗标检查方案化）。枚举由代码维护、不加 CHECK 约束（同 052 的取舍）。
# plugin_legacy = 旧流程：Word 任务窗格粘贴要求 + 插件只读工具，存量行全部是它；
# plugin = 插件新流程：导出文档副本上传，服务端引擎按检查方案判定；
# web = web 端：上传 docx，服务端引擎按检查方案判定。
CHANNEL_PLUGIN_LEGACY = "plugin_legacy"
CHANNEL_PLUGIN = "plugin"
CHANNEL_WEB = "web"
BLIND_CHECK_CHANNELS = frozenset({CHANNEL_PLUGIN_LEGACY, CHANNEL_PLUGIN, CHANNEL_WEB})

# 方案快照顶层的 billing 键（任务 35，49 号文档 §二 决定 8 / 9）：发起时按**启用**的检查项的目录支持方式
# 落定，之后不再变——
#   {"mode": "free"} 启用的检查项都不产生模型 / OCR 用量：发起不做余额预检；零用量结算不落消费流水与钱包流水；
#   {"mode": "paid"} 照旧：预检余额、按用量结算。
# 没有这个键的快照（任务 35 之前发起的）、写坏的、不认识的值，一律按 paid 对待。枚举由代码维护。
BILLING_FREE = "free"
BILLING_PAID = "paid"
BLIND_CHECK_BILLING_MODES = frozenset({BILLING_FREE, BILLING_PAID})


def snapshot_billing(snapshot: Any) -> dict[str, str] | None:
    """方案快照里的计费标记 ``{"mode": "free" | "paid"}``；快照不是字典、没有这个键或值不认识都返回 None。"""
    if not isinstance(snapshot, dict):
        return None
    billing = snapshot.get("billing")
    if not isinstance(billing, dict):
        return None
    mode = billing.get("mode")
    return {"mode": mode} if isinstance(mode, str) and mode in BLIND_CHECK_BILLING_MODES else None


def is_free_scheme_task(task: Any) -> bool:
    """方案化流程里发起时就判定为全免费的暗标检查任务（快照 ``billing.mode == free``）。

    只认行上发起时落定的标记，不看钱包现值。旧流程（``plugin_legacy``）没有方案快照，恒为 False。
    """
    if (getattr(task, "channel", None) or CHANNEL_PLUGIN_LEGACY) == CHANNEL_PLUGIN_LEGACY:
        return False
    return (snapshot_billing(getattr(task, "scheme_snapshot", None)) or {}).get("mode") == BILLING_FREE


class BlindCheckTask(Base):
    """One asynchronous compliance check for a Word document.

    旧流程（``channel = plugin_legacy``）强绑定 VSTO 工具会话，文档事实由插件只读采集；
    方案化流程（``plugin`` / ``web``）没有工具会话，按 ``scheme_snapshot`` 由服务端引擎判定。
    """

    __tablename__ = "blind_check_tasks"

    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # 仅旧流程有值（创建接口校验必填）；方案化流程为 NULL（迁移 054 改为可空）。
    tool_session_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("vsto_tool_sessions.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    requirement_text: Mapped[str] = mapped_column(Text, nullable=False)
    document_name: Mapped[str | None] = mapped_column(String(500), nullable=True)
    document_key: Mapped[str | None] = mapped_column(String(500), nullable=True)
    document_revision: Mapped[str | None] = mapped_column(String(255), nullable=True)
    snapshot_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    scope: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # ---- 方案化流程相关列（迁移 054）----
    channel: Mapped[str] = mapped_column(
        String(20),
        default=CHANNEL_PLUGIN_LEGACY,
        server_default=CHANNEL_PLUGIN_LEGACY,
        nullable=False,
    )
    # 所用预设方案的 ID；粘贴 / 上传要求解析出的方案为 NULL。不加外键：预设表由后续迁移建。
    scheme_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # 方案名称（平台模板名或用户填写的名称），历史列表的「规则名称」列。
    scheme_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 用户确认后的方案快照（SchemeSnapshot，49 号文档 §4.8）：
    # {name, source_kind, official_scheme_id, requirement_text, items: [CheckItem…], billing: {mode}}。
    # 只存快照——预设更新不影响已发起的检查。billing 见模块头部的说明（任务 35）。
    scheme_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # 待检文档 documents.id（方案化流程）。不加外键：文档被删除时由代码置空，任务与报告保留。
    document_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    # 带批注的文档副本路径；NULL = 尚未生成或已归档下线。
    annotated_file_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    annotated_generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(
        String(40), default="created", server_default="created", nullable=False, index=True
    )
    celery_task_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 取消原因（迁移 052）：user / session_closed / snapshot_stale / document_switched。
    # NULL = 历史行（本次改动之前所有取消都被记成「用户取消」），按用户原因对待。
    # 枚举与口径见 backend/services/blind_check_cancel.py；非用户原因结算时减免。
    cancel_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    billing_multiplier: Mapped[float | None] = mapped_column(Numeric(10, 4), nullable=True)
    # OCR 用量独立销售倍率快照（迁移 051）：NULL=结算不拆分（OCR 成本跟随功能倍率）
    ocr_billing_multiplier: Mapped[float | None] = mapped_column(Numeric(10, 4), nullable=True)
    billing_status: Mapped[str] = mapped_column(
        String(20), default="pending", server_default="pending", nullable=False, index=True
    )
    billing_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    billing_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    usage_finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    billing_settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped["User"] = relationship("User")
    tool_session: Mapped["VstoToolSession"] = relationship("VstoToolSession")
    findings: Mapped[list["BlindCheckFinding"]] = relationship(
        "BlindCheckFinding", back_populates="task", cascade="all, delete-orphan"
    )

    @property
    def billing(self) -> dict[str, str] | None:
        """这次检查怎么计费：方案快照里的 ``{"mode": "free" | "paid"}``（任务 35）。

        只读的派生属性、不是列：接口响应（``BlindCheckTaskResponse.billing``）据此带出同一个标记，
        旧流程与没有标记的快照为 None。
        """
        return snapshot_billing(self.scheme_snapshot)

    def __repr__(self) -> str:
        return f"<BlindCheckTask(id={self.id}, status={self.status})>"
