"""检查方案（方案化流程）里检查项与方案快照的数据约定。

任务 05（粘贴要求解析）产出、任务 06（发起检查）落库、任务 07（执行）消费的都是这一套结构；
前端的对应类型在 ``frontend/src/api/blindCheckScheme.ts``，两处要一起改。

口径（doc/workspace/49-blind-check-web-scheme.md §4.8）：

- 一条检查项 = 检测项目录里的一个检测项（``group_key`` + ``item_key``）+ 要求（``raw``）+ 是否启用 + 出处。
- **检查项不分等级**（2026-12-23 用户定：不符合暗标编制要求的就是废标项）：官方方案 / 粘贴要求 / 上传要求文档
  三条流程产出的每一条都是废标项，等级来源都是 ``scheme``。客户端不提交等级；``CheckItem`` 里的 ``level`` /
  ``level_source`` 只是服务端落库与读旧快照用的。
- 机器值 ``value`` 与展示串 ``display`` 只由服务端按检测项目录规范化得到
  （``services/blind_check_values.normalize_requirement``）。客户端只提交 ``raw``，不自己算；
  发起时服务端按 ``raw`` 重新规范化一遍，以服务端结果为准。
- 对不上检测项目录的要求成不了检查项：粘贴解析时作为「未解析的原句」原样返回给用户看。
- ``raw`` 为空表示未设置；开关项的空值按「否」（见取值规范化的空值口径）。
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

# 方案来源：官方方案 / 粘贴要求 / 上传要求文档
SchemeSourceKind = Literal["official", "paste", "upload"]
# 发起接口能指定的任务来源（任务 23）：web = web 端上传 docx 发起；plugin = 插件面板导出副本上传后发起。
# 旧流程（plugin_legacy）只由旧创建接口 POST /blind-check/tasks 落，不能从这里传。
SchemeStartChannel = Literal["web", "plugin"]
# 检查项等级（废标项 / 一般项 / 信息）；与 blind_check_values 的等级代码一致
ItemLevel = Literal["fatal", "normal", "info"]
# 等级怎么来的。检查项不分等级之后新产出的检查项都是 scheme（方案的统一口径）；
# official / default / user 三个值只为读改动之前落库的方案快照留着
LevelSource = Literal["official", "default", "user", "scheme"]
# 不分等级：每一条检查项都是废标项、来源都是 scheme
SCHEME_LEVEL: ItemLevel = "fatal"
SCHEME_SOURCE: LevelSource = "scheme"
# 检测项按什么方式判定（services/blind_check_catalog.classify_support_mode）；界面上的「能否自动检查」看它
SupportMode = Literal["deterministic", "heuristic", "semantic", "image", "layout"]

RAW_MAX_LENGTH = 1_000
REQUIREMENT_TEXT_MAX_LENGTH = 50_000
NOTE_MAX_LENGTH = 500
QUOTE_MAX_LENGTH = 2_000
WHERE_MAX_LENGTH = 200
MAX_ITEMS = 300
MAX_UNPARSED = 1_000
MAX_NOTES = 50
MAX_WARNINGS = 20
# 「分组.检测项」的长度上限：group_key 40 + 分隔点 + item_key 80
KEY_TEXT_MAX_LENGTH = 121
# 一次校验最多报多少对矛盾项。互斥表每一对检测项最多报一条，条数不会超过互斥表里成对的总数
# （测试 ``test_blind_check_scheme_conflicts`` 核对这个上限）。
MAX_CONFLICTS = 100


class CheckItemSource(BaseModel):
    """检查项的出处。"""

    kind: SchemeSourceKind
    # official：官方方案库里的方案 id（如 07-1）
    scheme_id: str | None = Field(default=None, max_length=40)
    # 要求的原文出处（逐字）与位置
    quote: str | None = Field(default=None, max_length=QUOTE_MAX_LENGTH)
    where: str | None = Field(default=None, max_length=WHERE_MAX_LENGTH)


class CheckItemInput(BaseModel):
    """客户端提交的一条检查项：不带机器值、不带等级，服务端规范化后补齐。"""

    group_key: str = Field(min_length=1, max_length=40)
    item_key: str = Field(min_length=1, max_length=80)
    raw: str | None = Field(default=None, max_length=RAW_MAX_LENGTH)
    # 要求的补充说明（如「图形、表格除外」）：给人看的备注，不参与取值规范化与判定
    note: str | None = Field(default=None, max_length=NOTE_MAX_LENGTH)
    enabled: bool = True
    source: CheckItemSource


class CheckItem(BaseModel):
    """一条检查项的完整形态（解析结果、方案快照里存的就是它）。"""

    group_key: str = Field(min_length=1, max_length=40)
    item_key: str = Field(min_length=1, max_length=80)
    group_label: str = Field(default="", max_length=40)
    label: str = Field(default="", max_length=200)
    raw: str | None = Field(default=None, max_length=RAW_MAX_LENGTH)
    # 要求的补充说明；不参与判定
    note: str | None = Field(default=None, max_length=NOTE_MAX_LENGTH)
    # 规范化机器值；None = 未设置
    value: Any = None
    # 规范化展示串；空串 = 未设置
    display: str = Field(default="", max_length=500)
    # 取值继承自哪一项（「同正文」这类继承标记解析出来的目标）；没有继承为 None
    inherit_from: list[str] | None = None
    # 规范化时不阻塞的提示（单位换算过、裸数字按什么理解、同一检测项多处提出同一要求……）
    warnings: list[str] = Field(default_factory=list, max_length=MAX_WARNINGS)
    # 检查项不分等级：新产出的检查项都是废标项、来源 scheme；另几个等级与来源只为读改动之前落库的快照留着
    level: ItemLevel = SCHEME_LEVEL
    level_source: LevelSource = SCHEME_SOURCE
    enabled: bool = True
    source: CheckItemSource


class SchemeStartRequest(BaseModel):
    """用确认过的检查项发起一次检查（任务 06 的入参）。"""

    document_id: UUID
    name: str = Field(min_length=1, max_length=200)
    source_kind: SchemeSourceKind
    official_scheme_id: str | None = Field(default=None, max_length=40)
    # paste / upload：用户确认时所依据的要求原文
    requirement_text: str | None = Field(default=None, max_length=REQUIREMENT_TEXT_MAX_LENGTH)
    items: list[CheckItemInput] = Field(min_length=1, max_length=MAX_ITEMS)
    # 任务来源（任务 23）：插件面板发起时传 "plugin"，缺省 "web"；取值只认这两个，其余 422
    channel: SchemeStartChannel = "web"


class SchemeBilling(BaseModel):
    """这次检查怎么计费：方案快照顶层的 ``billing``（任务 35，决定 8 / 9），发起时由服务端落定。

    ``free`` = 启用的检查项都不产生模型 / OCR 用量（目录支持方式全是 deterministic / heuristic / layout）：
    发起不做余额预检，零用量结算不落消费流水；``paid`` = 照旧预检余额、按用量结算。
    页面不提交这个字段（``SchemeStartRequest`` 里没有），只读。
    """

    mode: Literal["free", "paid"]


class SchemeSnapshot(BaseModel):
    """落库的方案快照（``blind_check_tasks.scheme_snapshot``）。"""

    name: str = Field(min_length=1, max_length=200)
    source_kind: SchemeSourceKind
    official_scheme_id: str | None = Field(default=None, max_length=40)
    requirement_text: str | None = Field(default=None, max_length=REQUIREMENT_TEXT_MAX_LENGTH)
    items: list[CheckItem] = Field(min_length=1, max_length=MAX_ITEMS)
    # 计费标记（任务 35）。缺省 None 只为兼容任务 35 之前落库的快照——那种快照按 paid 对待；
    # 发起接口落库时一定带值。
    billing: SchemeBilling | None = None

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# 粘贴要求解析 / 编辑校验 / 检测项目录（任务 05）
# ---------------------------------------------------------------------------


class SchemeParseRequest(BaseModel):
    """粘贴要求解析的入参：一段要求原文。"""

    requirement_text: str = Field(min_length=1, max_length=REQUIREMENT_TEXT_MAX_LENGTH)


class UnparsedSentence(BaseModel):
    """没能变成检查项的原句：原样返回给用户看，不带过。"""

    text: str = Field(min_length=1, max_length=QUOTE_MAX_LENGTH)
    reason: str = Field(default="", max_length=500)
    where: str | None = Field(default=None, max_length=WHERE_MAX_LENGTH)


class SchemeParseResponse(BaseModel):
    """粘贴解析的结果：能对上目录且取值规范化的检查项 + 未解析的原句 + 整体说明。

    一条都解析不出也是正常响应（items 为空、unparsed 列出原句）；只有模型调用失败或
    模型输出不是结构化数据时才报错（502 / 504）。
    """

    items: list[CheckItem] = Field(max_length=MAX_ITEMS)
    unparsed: list[UnparsedSentence] = Field(max_length=MAX_UNPARSED)
    notes: list[str] = Field(default_factory=list, max_length=MAX_NOTES)


class SchemeValidateRequest(BaseModel):
    """编辑后的检查项（不带机器值）。允许空列表：删光是编辑过程的合法状态，发起时才要求至少一条。"""

    items: list[CheckItemInput] = Field(max_length=MAX_ITEMS)


class SchemeItemError(BaseModel):
    """一条没通过规范化的检查项：``index`` 是它在入参 ``items`` 里的下标。"""

    index: int = Field(ge=0)
    message: str = Field(min_length=1, max_length=500)


class SchemeConflict(BaseModel):
    """两条同时生效、要求互相矛盾的检查项（任务 11，互斥表在 ``services/blind_check_scheme_conflicts``）。

    ``index_a`` / ``index_b`` 是它们在入参 ``items`` 里的下标；``key_a`` / ``key_b`` 是「分组.检测项」
    （如 ``pagesetup.no_page_number``）。只是提示：发起检查不因此拒绝，由用户决定停用哪一项。
    """

    index_a: int = Field(ge=0)
    index_b: int = Field(ge=0)
    # 把关的那一项：「不允许设置页码」这类
    key_a: str = Field(min_length=1, max_length=KEY_TEXT_MAX_LENGTH)
    # 与它矛盾的那一项
    key_b: str = Field(min_length=1, max_length=KEY_TEXT_MAX_LENGTH)
    # 为什么冲突、建议怎么办（可直接展示）
    message: str = Field(min_length=1, max_length=1000)
    # 建议停用的那一条（下标与「分组.检测项」）；两项只能留一个、不替用户定时为 None
    disable_index: int | None = Field(default=None, ge=0)
    disable_key: str | None = Field(default=None, max_length=KEY_TEXT_MAX_LENGTH)


class SchemeValidateResponse(BaseModel):
    """规范化通过的检查项（保持入参的相对顺序）+ 没通过的逐项错误（指回入参下标）+ 同时启用的矛盾项。"""

    items: list[CheckItem] = Field(max_length=MAX_ITEMS)
    errors: list[SchemeItemError] = Field(max_length=MAX_ITEMS)
    # 互相矛盾的检查项对（任务 11）：不影响能不能发起，页面据此提示
    conflicts: list[SchemeConflict] = Field(default_factory=list, max_length=MAX_CONFLICTS)


class CatalogOption(BaseModel):
    """枚举型检测项的一个可选项（值与界面名称，来自模板库）。"""

    value: str | int | float | bool | None
    label: str = Field(max_length=500)


class CatalogItem(BaseModel):
    """检测项目录里的一个检测项（给「添加检查项」与「能否自动检查」用）。"""

    group_key: str
    group_label: str
    item_key: str
    label: str
    aliases: list[str]
    # select / num / check / font / textarea
    field_type: str
    unit: str | None
    options: list[CatalogOption] | None
    # 目录默认等级（fatal / normal / info；目录里标「关闭」的记 normal）
    default_level: ItemLevel
    support_mode: SupportMode
    help: str | None


class CatalogGroup(BaseModel):
    key: str
    label: str
    items: list[CatalogItem]


class SchemeCatalogResponse(BaseModel):
    """检测项目录（只读；旧口径与隐藏的字段不在其中）。"""

    groups: list[CatalogGroup]


# ---------------------------------------------------------------------------
# 上传要求文档解析（任务 10）
# ---------------------------------------------------------------------------

# 上传的要求文档支持的文件类型
SchemeDocKind = Literal["docx", "pdf", "txt"]


class SchemeDocRegion(BaseModel):
    """定位到的一处暗标相关章节（docx / txt 是段落区间，pdf 是页区间）。"""

    # 区间标签：「第 12 段」「第 12～48 段」「第 3～5 页」
    label: str = Field(min_length=1, max_length=60)
    # 这一处定位到的非空白字符数
    chars: int = Field(ge=0)
    # 相关度：暗标词与格式要求词的命中加权累计，越大越相关
    relevance: int = Field(ge=0)
    # 这一处有没有交给模型解析（定位到的处数超过上限时，相关度低的几处不解析）
    parsed: bool = True


class SchemeDocumentInfo(BaseModel):
    """上传的要求文档本身：抽出了多少文字、定位到哪几处、有没有截断。"""

    filename: str = Field(min_length=1, max_length=255)
    kind: SchemeDocKind
    # pdf 的页数；docx / txt 为 None
    pages: int | None = Field(default=None, ge=0)
    # docx / txt 的非空段数；pdf 为 None
    paragraphs: int | None = Field(default=None, ge=0)
    # 抽出的非空白字符数
    chars: int = Field(ge=0)
    # 疑似扫描件：没有文字层的页占到两成以上（占到六成以上时接口直接返回 422，不会出现在响应里）
    likely_scanned: bool = False
    # pdf：没有文字层的页数（扫描页 / 图片页 / 空白页）；docx / txt 为 None
    pages_without_text: int | None = Field(default=None, ge=0)
    # docx：从文本框里读进来的段数；pdf / txt 为 None
    text_box_paragraphs: int | None = Field(default=None, ge=0)
    # 是否定位到暗标相关章节。为假时 items / unparsed 都为空，notes 里有一句说明
    located: bool
    # 定位到的区间，按文档顺序
    regions: list[SchemeDocRegion]
    # 定位到的内容超过解析上限：只解析了相关度最高的几处，可能有遗漏
    truncated: bool = False


class SchemeDocumentParseResponse(SchemeParseResponse):
    """上传要求文档的解析结果。

    ``items`` / ``unparsed`` / ``notes`` 与粘贴解析同一套（``source.kind`` 为 ``upload``，
    ``source.where`` 是「第 N 段」或「第 N 页」）；另带文档信息 ``document`` 与定位到的原文
    ``requirement_text``——发起检查时作为 ``requirement_text`` 存进方案快照。
    没定位到暗标要求也是正常响应（``document.located`` 为假、``items`` 为空）。
    """

    document: SchemeDocumentInfo
    # 定位到并实际解析的原文，按文档顺序；没定位到时为空串
    requirement_text: str = Field(default="", max_length=REQUIREMENT_TEXT_MAX_LENGTH)
