"""暗标检测项目录（doc/workspace/49-blind-check-web-scheme.md §4.1）。

方案化检查按目录逐项判定：目录是从检测项目录定义
``docs/blind_check_rules/catalog/platform_rule_schema.json`` 导入的 214 个检测项定义
（分组、key、中文名、类型、默认等级、取值选项、别名），外加两个本项维护的字段——
``support_mode``（按什么方式判定）与 ``implemented``（检查引擎是否已实现该项）。

导入（``backend/scripts/import_blind_check_catalog.py``）按 (group_key, item_key) 幂等
upsert，**不会把 ``implemented`` 改回 false**（除非显式 ``--reset-implemented``）。
"""

from typing import Any

from sqlalchemy import JSON, Boolean, String, Text, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class BlindCheckItemCatalog(Base):
    """检测项目录的一行：一个 (分组, key) 唯一确定的检测项定义。"""

    __tablename__ = "blind_check_item_catalog"
    __table_args__ = (
        UniqueConstraint("group_key", "item_key", name="uq_blind_check_item_catalog_group_item"),
    )

    # pagesetup / toc / heading / body / paragraph / figure / content / other
    group_key: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    # 模板库 rule_schema 里的字段 key，如 margin_top_cm、size_half_points、no_header_footer
    item_key: Mapped[str] = mapped_column(String(60), nullable=False)
    label: Mapped[str] = mapped_column(String(100), nullable=False)
    # select / num / check / font / textarea（模板库字段类型）
    field_type: Mapped[str] = mapped_column(String(20), nullable=False)
    unit: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # fatal / normal / info / off（模板库 level）
    default_level: Mapped[str] = mapped_column(String(10), nullable=False)
    # 模板库 default 的 JSON 文本（字符串带引号，数字 / 布尔 / 列表原样），json.loads 还原；
    # 模板库没有默认值（或为 null）时为 NULL。
    default_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 取值选项 [[value, label], ...]；value 可能是数字也可能是字符串，按模板库原样保存
    options: Mapped[list[list[Any]] | None] = mapped_column(JSON, nullable=True)
    aliases: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    # deterministic / heuristic / semantic / image / layout
    #（分层口径见 services/blind_check_catalog.py）
    support_mode: Mapped[str] = mapped_column(String(20), nullable=False)
    # 本项维护：检查引擎是否已实现该项。目录导入只增不减，免得重新导入把已实现的项打回去。
    implemented: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # 模板库里没有对应列、但值得留着的定义信息：help（判定说明）、空值口径
    # （empty_label / empty_value）、单位选项、分组中文名、schema 版本与抓取时间……
    extra: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    def __repr__(self) -> str:
        return f"<BlindCheckItemCatalog(id={self.id}, group={self.group_key}, item={self.item_key})>"
