"""官方方案（按省选择，市县方案在所属省的下面）的接口模型（任务 09，doc/workspace/49-blind-check-web-scheme.md §二 决定 7）。

三个只读接口的数据形状，对应 ``backend/api/blind_check_official.py``；数据来自
``services/blind_check_official_schemes``（运行时读官方方案库 ``docs/blind_check_rules/``，不建表）：

- ``GET /blind-check/scheme/official/provinces`` → :class:`OfficialProvincesResponse`（只列有可选方案的省）；
- ``GET /blind-check/scheme/official?province=&keyword=`` → :class:`OfficialSchemeListResponse`（列表不带检查项；
  关键字模糊检索——多词、错字、跳过的字、相关性排序，带命中方式与高亮区间）；
- ``GET /blind-check/scheme/official/{scheme_id}`` → :class:`OfficialSchemeDetail`（元数据 + 检查项 + 未导入清单）。

检查项就是方案化流程的 :class:`CheckItem`（``source.kind='official'``）；前端的对应类型在
``frontend/src/api/blindCheckOfficialScheme.ts``。这里的模型只做输出，不接收任何请求体。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from backend.schemas.blind_check_scheme import CheckItem, SupportMode


class OfficialProvince(BaseModel):
    """省份下拉里的一项。"""

    province: str
    # 官方链接表里的省份序号（方案 id 的前半段，如 05）
    seq: int
    # 该省可选的方案数
    scheme_count: int
    # 整体采集状态（已提取 / 部分提取……）
    status: str
    # 该省全部可选方案的可导入检查项总数
    import_count: int


class OfficialProvincesResponse(BaseModel):
    """有可选方案的省（按省份序号排序）。"""

    provinces: list[OfficialProvince]


class OfficialSchemeSummary(BaseModel):
    """一条可选的官方方案（列表用，不带检查项）。"""

    id: str
    province: str
    seq: int
    title: str
    # 发起检查时用的方案名（省份 + 标题）
    name: str
    doc_no: str
    issuer: str
    published_on: str
    effective_on: str
    valid_until: str
    scope: str
    # 征求意见稿：正式印发后数值与后果可能变化
    draft: bool
    status: str
    # md「来源类别」原文（省级专门文件 / 省级示范文本 / 市级文件……）
    source_kind: str
    # 地市 / 区县文件（来源类别是市级写法，或行政层级是 市级 / 区县级 / 项目层面）
    is_city: bool
    # 行政层级（国家级 / 省级 / 市级 / 区县级 / 项目层面）；首轮的省级方案没有这个字段，是空串
    admin_level: str = ""
    # 适用地区全称（如「广东省潮州市」）；省级方案是空串
    region: str = ""
    # 只针对单个项目的公告（行政层级是「项目层面」）：要求不通用，仅供参考
    is_project: bool = False
    # text（文字层）/ ocr（整份 OCR）/ mixed
    text_kind: str
    # 取回的文本全部或部分来自 OCR：数值以两次识别一致为准，仍建议对照原件
    ocr_sourced: bool
    source_url: str
    collected_at: str
    # 可导入的检查项数
    item_count: int
    # 未导入的行数（带原因，见详情）
    skipped_count: int
    # 检查项表里的行数 = item_count + skipped_count
    row_count: int
    # 采集时登记的待复核事项数
    needs_review_count: int


class OfficialSchemeListItem(OfficialSchemeSummary):
    """列表里的一条方案：摘要之外带关键字命中的区间。"""

    # 字段名（title / doc_no / issuer / region / scope）→ 原文里命中的区间 [起, 止)，止点不含；没有关键字或是近似命中时可能为空
    highlights: dict[str, list[tuple[int, int]]] = Field(default_factory=dict)


class OfficialSchemeListResponse(BaseModel):
    """按省筛选 + 关键字模糊检索后的方案列表（按相关性从高到低）。"""

    items: list[OfficialSchemeListItem]
    total: int
    # 回显筛选条件（去掉首尾空白；没传为 null）
    province: str | None
    keyword: str | None
    # 命中方式：exact = 每个词都在每个列出的方案里完全一致；fuzzy = 有的词是近似对上的（错字、跳过的字）；
    # partial = 没有方案对上全部词，列出的是对上了其中一部分的。没有关键字或没有结果时是 exact
    match_mode: Literal["exact", "fuzzy", "partial"] = "exact"


class OfficialSkippedRow(BaseModel):
    """检查项表里没进检查项的一行，带原因。"""

    # 表内行号（从 1 起，不含表头）
    row: int
    group: str
    label: str
    value: str
    # 「等级」列原文；检查项表不写这一列，正常是空串（写了别的内容而未导入的行原样带出来）
    level: str
    # 原因键：unmapped / legacy_item / value_gap / conflict / duplicate / empty / bad_level / too_long / limit
    reason: str
    # 原因的中文名
    reason_label: str
    # 给人看的说明（采集时登记的说明、与第几行冲突……）
    detail: str


class OfficialItem(BaseModel):
    """一条可导入的检查项：``check`` 是完整形态（与发起接口规范化出来的同一套字段），另带界面要用的几样。

    官方方案的检查项不分等级：每一条都是废标项（``check.level='fatal'``、``check.level_source='scheme'``）。
    """

    row: int
    check: CheckItem
    # 判定方式（deterministic / heuristic / semantic / image / layout）：界面上的「能否自动检查」
    support_mode: SupportMode
    # 出处引文是怎么对上的：segment = 收窄到引文里的一小段；line = 整条引文；none = 没对上，出处留空
    quote_match: str


class OfficialLevelBasis(BaseModel):
    """原文里写明后果的句子（JSON ``level_basis``）：只给界面展示，检查项的等级不从它来。"""

    # 原文对这一句规定的处理（废标项 / 一般项 / 信息）
    level: str
    quote: str
    where: str


class OfficialReviewNote(BaseModel):
    """采集时记下的待复核事项。"""

    what: str
    detail: str


class OfficialMissingFile(BaseModel):
    """本省没取到的文件（取不到就如实标注，不用第三方解读补）。"""

    what: str
    problem: str


class OfficialQuoteLine(BaseModel):
    """「招标原文」下的一行逐字引文。"""

    where: str = Field(description="位置标注（如「第九章 技术标 二、（二）5.排版要求」）")
    text: str


class OfficialSchemeDetail(OfficialSchemeSummary):
    """一条可选的官方方案：元数据 + 检查项 + 未导入清单 + 原文里写明后果的句子 + 待复核事项 + 原文引文。"""

    # md 的「录入说明」
    entry_note: str
    # JSON 的 notes（日期口径、来源说明……）
    notes: str
    items: list[OfficialItem]
    skipped: list[OfficialSkippedRow]
    level_basis: list[OfficialLevelBasis]
    needs_review: list[OfficialReviewNote]
    quotes: list[OfficialQuoteLine]
    missing_files: list[OfficialMissingFile]
    # 未导入原因键 → 中文名
    reason_labels: dict[str, str]
