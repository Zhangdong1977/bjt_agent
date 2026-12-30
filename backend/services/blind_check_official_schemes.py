"""官方方案库的装载（doc/workspace/49-blind-check-web-scheme.md §二 决定 7 / §三 / §4.2「官方方案」，任务 09）。

官方方案库 ``docs/blind_check_rules/`` 随代码走：``rules_md/<省>.md`` 每省一个文件、每条方案一个二级标题
（检查项表 ``| 分组 | 检测项 | 要求 |`` + ``**招标原文**`` 下的逐字引文），``sources/<省>.json`` 是
方案元数据（文号、发布机关、日期、适用范围、是否征求意见稿、采集状态、原文里写明后果的句子、对不上目录的行……）。
本模块在运行时**读文件**把它变成可选的官方方案与检查项——不建表、不做迁移、不碰数据库；
读取结果按目录内全部文件的修改时间缓存（照 05 的 ``blind_check_scheme_catalog.load_catalog``）。

省文件里除了省级方案，还可以有同一省的市县方案（方案编号仍是「省份序号-清单行号」，JSON 方案元数据多两个可选字段
``admin_level`` 行政层级 / ``region`` 适用地区）；界面按省选，再按地区或关键字挑到市县那一条——关键字的模糊检索
（多词、错字、跳过的字、相关性排序、命中高亮）在 ``blind_check_scheme_search``，这里只经 ``OfficialSchemeLibrary.search`` 转调。

装载口径（任务卡 09「做法」）：
* 只装载采集状态为「已提取 / 部分提取」且至少一条可导入检查项的方案；
* 表内每一行都有去向——成了检查项，或进「未导入」清单并带原因（``REASON_LABELS``）：
  对不上目录 / 只对得上已停用的旧口径检测项 / 取值无法规范化 / 要求留空 / 「等级」列写了别的内容 /
  同一检测项两行取值不同（后一行不导入，绝不悄悄只留一行）/ 超出字段上限 / 超过一次检查的条数上限；
* 检查项就是 ``CheckItemInput``（``source.kind='official'``）：``raw`` 原样取表里的「要求」；
* **官方方案的检查项不分等级**（2026-12-23 定的口径：不符合暗标编制要求的就是废标项）：一律 ``level='fatal'``、
  ``level_source='scheme'``，不带逐行的等级依据与备注；检查项表不写「等级」列（旧库的四列写法里第四列只认
  「废标项」或留空，写别的按「等级」列写得不合法不导入）。JSON ``level_basis`` 里登记的「原文里写明后果的句子」
  只给界面展示，等级不从它来——原文没写后果的文件照样是废标项；
* 「对得上目录」「取值能规范化」与发起接口 ``api/blind_check._normalize_items`` 用同一套函数、同一份目录
  （``blind_check_catalog.resolve_item`` + ``normalize_requirement``），所以装载时能导入的行，发起时出得了完整形态。

``build_library`` 是纯函数（目录 + schema 进，``OfficialSchemeLibrary`` 出），纯读、幂等；核对脚本
``backend/scripts/blind_check_official_verify.py`` 拿装载结果与源文件逐条比对。库写坏了（方案 id 重复、
md 与 JSON 对不上、表里有解析不出来的行……）直接抛 ``OfficialSchemeLibraryError``——库是检查项的来源，不带病装载。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import unicodedata
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from backend.schemas.blind_check_scheme import (
    MAX_ITEMS,
    QUOTE_MAX_LENGTH,
    SCHEME_LEVEL,
    SCHEME_SOURCE,
    WHERE_MAX_LENGTH,
    CheckItem,
    CheckItemInput,
    CheckItemSource,
)
from backend.services.blind_check_catalog import (
    DEFAULT_RULES_MD_DIR,
    DEFAULT_SCHEMA_PATH,
    build_label_index,
    load_schema,
    resolve_item,
    schema_specs,
)
from backend.services.blind_check_rules_md import RuleItem, RuleTable, parse_rules_markdown
from backend.services.blind_check_scheme_catalog import CatalogEntry, SchemeCatalog, build_catalog, is_active_field
from backend.services.blind_check_scheme_search import MODE_EXACT, SearchDoc, search as search_docs
from backend.services.blind_check_values import (
    FATAL,
    FieldSpec,
    NormalizedValue,
    normalize_level,
    normalize_requirement,
)

logger = logging.getLogger(__name__)

LIBRARY_DIR: Path = DEFAULT_RULES_MD_DIR.parent
SCHEMA_PATH: Path = DEFAULT_SCHEMA_PATH
# 只有这两种采集状态的方案才可能被装载（49 号 §二 决定 7 ③）
LOADABLE_STATUSES: tuple[str, ...] = ("已提取", "部分提取")
# 检查项不分等级（2026-12-23 定的口径：不符合暗标编制要求的就是废标项）：官方方案的每一条都是废标项，
# 等级来源记 scheme（方案的统一口径，粘贴 / 上传流程也是它）——既不是原文写明，也不是检测项目录的默认等级
SCHEME = SCHEME_SOURCE

# ---------------------------------------------------------------------------
# 未导入的原因
# ---------------------------------------------------------------------------
UNMAPPED = "unmapped"  # 对不上检测项目录
LEGACY_ITEM = "legacy_item"  # 只对得上已停用（旧口径 / 隐藏）的检测项
VALUE_GAP = "value_gap"  # 取值无法规范化
CONFLICT = "conflict"  # 同一检测项两行取值不同：留先出现的，这一行不导入
DUPLICATE = "duplicate"  # 同一检测项两行取值相同：并入先出现的那一行
EMPTY = "empty"  # 「要求」留空（由招标人填）
BAD_LEVEL = "bad_level"  # 旧库的四列写法里「等级」列写了「废标项」以外的内容（官方方案的检查项不分等级）
TOO_LONG = "too_long"  # 要求或出处超出检查项的字段上限
LIMIT = "limit"  # 可导入的检查项超过一条方案能发起的上限（MAX_ITEMS），多出来的不导入

REASON_LABELS: dict[str, str] = {
    UNMAPPED: "对不上检测项目录",
    LEGACY_ITEM: "只对得上已停用的旧口径检测项",
    VALUE_GAP: "取值无法规范化",
    CONFLICT: "同一检测项在本方案里有两行且取值不同",
    DUPLICATE: "与前面一行是同一检测项、同一取值，已并入",
    EMPTY: "要求留空（由招标人在招标文件里填）",
    BAD_LEVEL: "「等级」列写了别的内容（官方方案的检查项不分等级）",
    TOO_LONG: "要求或出处超出检查项的字段上限",
    LIMIT: f"方案的可导入检查项超过一次检查的上限（{MAX_ITEMS} 条），超出部分未导入",
}

# 出处引文是怎么对上的：segment = 对到了引文里的一小段；line = 整条引文；none = 没对上，出处留空
QUOTE_SEGMENT = "segment"
QUOTE_LINE = "line"
QUOTE_NONE = "none"


class OfficialSchemeLibraryError(ValueError):
    """官方方案库读不出来或数据自相矛盾（目录缺失、JSON 写坏、方案 id 重复、md 与 JSON 对不上……）。"""


# ---------------------------------------------------------------------------
# 数据结构（纯数据；接口层再转成 pydantic 模型）
# ---------------------------------------------------------------------------

# CheckItemInput 的字段：CheckItem 里挑这些出来就是提交形态
_INPUT_FIELDS = ("group_key", "item_key", "raw", "note", "enabled", "source")


@dataclass(frozen=True)
class QuoteLine:
    """「**招标原文**」下的一行引文。"""

    where: str  # 【】里的位置标注（如「第九章 技术标 二、（二）5.排版要求」）
    text: str  # 引文正文（逐字；行尾的〔注〕不在此列）


@dataclass(frozen=True)
class LevelBasis:
    """JSON ``level_basis`` 里的一条：原文里写明后果的句子，只给界面展示（等级不从它来）。"""

    level: str  # 原文对这一句规定的处理（废标项 / 一般项 / 信息）
    quote: str
    where: str


@dataclass(frozen=True)
class ReviewNote:
    """采集时记下的待复核事项（JSON ``needs_review``）。"""

    what: str
    detail: str


@dataclass(frozen=True)
class MissingFile:
    """本省没取到的文件（JSON ``unresolved``）。"""

    what: str
    problem: str


@dataclass(frozen=True)
class SkippedRow:
    """表里没进检查项的一行，带原因。"""

    row: int  # 表内行号（从 1 起，不含表头）
    group: str
    label: str
    value: str
    level: str  # 「等级」列原文（库里的表不写这一列，是空串）
    reason: str  # REASON_LABELS 里的键
    detail: str  # 给人看的原因：JSON 里登记的说明、规范化的报错、与第几行冲突……


@dataclass(frozen=True)
class OfficialItem:
    """一条可导入的检查项。``check`` 是完整形态（与发起接口规范化出来的同一套字段），另带界面要用的几样。"""

    row: int
    check: CheckItem
    # 判定方式（deterministic / heuristic / semantic / image / layout），界面上的「能否自动检查」
    support_mode: str
    # 出处引文是怎么对上的（QUOTE_*）
    quote_match: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.check.group_key, self.check.item_key)

    def to_input(self) -> CheckItemInput:
        """提交形态：发起检查时放进 ``SchemeStartRequest.items`` 的就是它。"""
        return CheckItemInput.model_validate(self.check.model_dump(include=set(_INPUT_FIELDS)))


@dataclass(frozen=True)
class OfficialScheme:
    """一条可选的官方方案：元数据 + 可导入的检查项 + 未导入清单 + 原文里写明后果的句子 + 待复核事项 + 原文引文。"""

    id: str
    province: str
    seq: int
    title: str
    # 发起检查时的方案名（省份 + 标题，不超过 SchemeStartRequest.name 的上限）
    name: str
    doc_no: str
    issuer: str
    published_on: str
    effective_on: str
    valid_until: str
    scope: str
    draft: bool
    status: str
    # md「- 核对：」行里的「来源类别」原文（省级专门文件 / 省级示范文本（通知附件1）……）
    source_kind: str
    # 市县文件：来源类别以「市级 / 地市 / 区县 / 区级 / 县级」开头，或 JSON 的 admin_level 是 市级 / 区县级 / 项目层面
    is_city: bool
    # text（文字层）/ ocr（整份 OCR）/ mixed
    text_kind: str
    source_url: str
    collected_at: str
    # md 的「**录入说明**」
    entry_note: str
    # JSON 的 notes
    notes: str
    items: tuple[OfficialItem, ...] = ()
    skipped: tuple[SkippedRow, ...] = ()
    # JSON level_basis：原文里写明后果的句子（废标项 / 一般项 / 信息），只给界面展示；检查项的等级一律是废标项，不从它来
    level_basis: tuple[LevelBasis, ...] = ()
    needs_review: tuple[ReviewNote, ...] = ()
    quotes: tuple[QuoteLine, ...] = ()
    missing_files: tuple[MissingFile, ...] = ()
    # 行政层级（国家级 / 省级 / 市级 / 区县级 / 项目层面）；首轮的省级方案没有这个字段，是空串
    admin_level: str = ""
    # 适用地区全称（如「广东省潮州市」）；省级方案是空串
    region: str = ""

    @property
    def is_project(self) -> bool:
        """只针对单个项目的公告（``admin_level`` 是「项目层面」）：要求不通用，界面上标「仅供参考」。"""
        return self.admin_level == PROJECT_LEVEL

    @property
    def row_count(self) -> int:
        """表内行数 = 可导入 + 未导入。"""
        return len(self.items) + len(self.skipped)

    @property
    def import_count(self) -> int:
        return len(self.items)

    @property
    def skipped_count(self) -> int:
        return len(self.skipped)

    @property
    def needs_review_count(self) -> int:
        return len(self.needs_review)

    @property
    def ocr_sourced(self) -> bool:
        return self.text_kind in ("ocr", "mixed")


@dataclass(frozen=True)
class ExcludedScheme:
    """库里有、但没有被装载的方案（采集状态不可用，或没有一条可导入的检查项）。"""

    id: str
    province: str
    title: str
    status: str
    row_count: int
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class OfficialProvince:
    """省份下拉里的一项：只列有可选方案的省。"""

    province: str
    seq: int
    scheme_count: int
    status: str  # 整体采集状态（JSON overall_status）
    import_count: int


@dataclass(frozen=True)
class OfficialSchemeLibrary:
    """一次装载的结果：可选的方案（按省份序号、方案编号排序）、被排除的方案、有可选方案的省。"""

    directory: Path
    provinces: tuple[OfficialProvince, ...]
    schemes: tuple[OfficialScheme, ...]
    excluded: tuple[ExcludedScheme, ...]
    by_id: dict[str, OfficialScheme]

    def get(self, scheme_id: str | None) -> OfficialScheme | None:
        """按方案 id 取（``05-1`` 这种；不计首尾空白）；没有返回 None。"""
        return self.by_id.get((scheme_id or "").strip())

    def search(self, *, province: str | None = None, keyword: str | None = None) -> SchemeSearch:
        """按省筛选（省名完全一致）+ 关键字模糊检索，结果按相关性从高到低。

        检索口径在 :mod:`backend.services.blind_check_scheme_search`（多词、错字、跳过的字、部分命中与排序）。
        传了没有可选方案的省名、或关键字对不上任何方案，``schemes`` 是空的。
        """
        wanted_province = (province or "").strip()
        pool = tuple(scheme for scheme in self.schemes if not wanted_province or scheme.province == wanted_province)
        outcome = search_docs(tuple(SearchDoc(scheme.id, _searchable_fields(scheme)) for scheme in pool), (keyword or "").strip())
        by_id = {scheme.id: scheme for scheme in pool}
        return SchemeSearch(
            schemes=tuple(by_id[item.key] for item in outcome.items),
            mode=outcome.mode,
            highlights={item.key: item.highlights for item in outcome.items if item.highlights},
        )

    def list_schemes(self, *, province: str | None = None, keyword: str | None = None) -> list[OfficialScheme]:
        """按省筛选 + 关键字模糊检索出的方案（只要方案本身时用；要高亮区间与命中方式用 :meth:`search`）。"""
        return list(self.search(province=province, keyword=keyword).schemes)


@dataclass(frozen=True)
class SchemeSearch:
    """一次关键字检索的结果。"""

    schemes: tuple[OfficialScheme, ...]  # 按相关性从高到低
    # 检索模块的 MODE_EXACT（每个词都完全一致）/ MODE_FUZZY（有的词是近似对上的）/ MODE_PARTIAL（没有方案对上全部词）
    mode: str = MODE_EXACT
    # 方案 id → 字段名 → 原文里命中的区间（左闭右开，已合并）；没有关键字时是空的
    highlights: dict[str, dict[str, tuple[tuple[int, int], ...]]] = field(default_factory=dict)


def _searchable_fields(scheme: OfficialScheme) -> dict[str, str]:
    """方案里参与检索的字段（权重与顺序见 ``blind_check_scheme_search.FIELD_WEIGHTS``）。"""
    return {
        "title": scheme.title,
        "doc_no": scheme.doc_no,
        "issuer": scheme.issuer,
        "region": scheme.region,
        "scope": scheme.scope,
        "province": scheme.province,
    }


# ---------------------------------------------------------------------------
# 文字小工具
# ---------------------------------------------------------------------------

# 二级标题开头的方案编号：<两位序号>-<子序号>（与 blind_check_rules_md 的口径一致）
_SCHEME_ID_RE = re.compile(r"[0-9]{2}-[0-9]{1,3}")
_QUOTE_LOCATION_RE = re.compile(r"^【([^】]*)】\s*")
# 引文行尾的〔注：…〕是采集时的说明，不是原文
_QUOTE_NOTE_RE = re.compile(r"〔[^〕]*〕\s*$")


def _tight(text: str) -> str:
    """全角转半角、不分大小写、去掉全部空白；标点保留（用来按「数字 + 单位」找取值）。"""
    return "".join(unicodedata.normalize("NFKC", text or "").casefold().split())


def parse_meta_line(line: str) -> dict[str, str]:
    """md 的「- 核对：」行 → ``{字段名: 值}``：字段之间用全角竖线分隔，每个字段是「名称：值」。"""
    if "：" in line:
        body = line.split("：", 1)[1]
    elif ":" in line:
        body = line.split(":", 1)[1]
    else:
        return {}
    fields: dict[str, str] = {}
    for part in body.split("｜"):
        name, separator, value = part.partition("：") if "：" in part else part.partition(":")
        if separator:
            fields[name.strip()] = value.strip()
    return fields


def parse_quote_lines(text: str) -> dict[str, tuple[QuoteLine, ...]]:
    """md 全文 → ``{二级标题: (引文行, …)}``：``**招标原文**`` 之后、下一个二级标题之前、以 ``>`` 开头的行。

    每行是 ``> 【位置】原文``，位置之后到行尾是一段连续的原文；行尾的 ``〔注：…〕`` 是采集时的说明，不算原文。
    """
    result: dict[str, list[QuoteLine]] = {}
    current: str | None = None
    in_source = False
    for line in text.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            result[current] = []
            in_source = False
            continue
        if current is None:
            continue
        if not in_source:
            in_source = line.startswith("**招标原文**")
            continue
        if not line.startswith(">"):
            continue
        body = line[1:].strip()
        location = _QUOTE_LOCATION_RE.match(body)
        where = location.group(1).strip() if location else ""
        quote = _QUOTE_NOTE_RE.sub("", body[location.end():] if location else body).strip()
        result[current].append(QuoteLine(where=where[:WHERE_MAX_LENGTH], text=quote))
    return {title: tuple(lines) for title, lines in result.items()}


def _scheme_sort_key(scheme_id: str) -> tuple[int, int]:
    province_seq, _, number = scheme_id.partition("-")
    return int(province_seq), int(number)


# ---------------------------------------------------------------------------
# 表里的一行 → 在原文引文里找对应的那一句
# ---------------------------------------------------------------------------
# md 里没有「第几行对应第几条引文」的登记，只能按证据对：取值里的数字 / 字体 / 字号 / 选项在引文里出现
# （值证据），检测项名字里的词在引文里出现（词证据）。先按整条引文打分选一条；取值在那条引文里恰好只落在
# 一小段上时，收窄到那一小段（带上它前面的小标题）。对不上就把出处留空（quote_match=none），不硬凑。

# 「要求」列里的词：数字（含小数点）/ 拉丁字母串 / 一串汉字
_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?|[A-Za-z]+(?:[._-][A-Za-z0-9]+)*|[\u4e00-\u9fff]+")
# 数字后面的单位 → 单位类（「2.15厘米」与「2.15cm」是同一个取值）；None = 不是单位
_UNIT_CLASS: tuple[tuple[str, str], ...] = (
    ("字符", "char"), ("厘米", "len"), ("公分", "len"), ("毫米", "mm"), ("cm", "len"), ("mm", "mm"),
    ("磅", "pt"), ("pt", "pt"), ("页", "page"), ("字", "char"), ("级", "level"), ("行", "line"), ("倍", "multiple"),
)
_UNIT_PATTERN: dict[str, str] = {
    "char": r"(?:个?字符|字)", "len": r"(?:厘米|cm|公分)", "mm": r"(?:毫米|mm)", "pt": r"(?:磅|pt)",
    "page": r"页", "level": r"级", "line": r"行", "multiple": r"倍",
}
# 一到十的中文数字（原文常写「两个字符」「三号」）
_SMALL_NUMBERS = {1: "一", 2: "二|两", 3: "三", 4: "四", 5: "五", 6: "六", 7: "七", 8: "八", 9: "九", 10: "十"}
# 只表单位或语气的词，不当值证据
_FILLER_TOKENS = frozenset({"厘米", "公分", "毫米", "磅", "页", "字符", "字", "级", "行", "倍", "个", "是", "否", "或", "和", "及", "与", "至", "到"})


@dataclass(frozen=True)
class _Probe:
    """取值里的一个词在原文里的找法：``pattern`` 匹配 ``_tight`` 之后的引文，``weight`` 是它的分量。"""

    pattern: re.Pattern[str]
    weight: float


def _unit_class(token: str) -> str | None:
    for prefix, name in _UNIT_CLASS:
        if token.startswith(prefix):
            return name
    return None


def value_probes(raw: str) -> tuple[_Probe, ...]:
    """「要求」原文 → 值证据：数字带单位按「数字 + 同类单位」找，其余的词原样找；开关项（是 / 否）没有值证据。"""
    tokens = _TOKEN_RE.findall(raw or "")
    probes: list[_Probe] = []
    for index, token in enumerate(tokens):
        following = tokens[index + 1] if index + 1 < len(tokens) else ""
        if token[0].isdigit():
            alternatives = [re.escape(token)]
            value = float(token)
            if value.is_integer() and 1 <= value <= 10:
                alternatives.append(_SMALL_NUMBERS[int(value)])
            # 数字后面紧跟的是汉字单位（「2字符」「2.15厘米」）才按「数字 + 同类单位」找；「29.7cm」按裸数字也能找到
            unit = _unit_class(following) if following and not following[0].isascii() else None
            body = rf"(?:{'|'.join(alternatives)})" + (rf"(?:{_UNIT_PATTERN[unit]})" if unit else r"(?![0-9])")
            probes.append(_Probe(re.compile(rf"(?<![0-9.]){body}"), 1.0 if len(token) > 1 else 0.5))
            continue
        if token.isascii():
            if len(token) >= 2:
                probes.append(_Probe(re.compile(re.escape(token.casefold())), 1.0))
            continue
        if token not in _FILLER_TOKENS and len(token) >= 2:
            probes.append(_Probe(re.compile(re.escape(token)), 1.0))
    return tuple(probes)


def evidence(probes: tuple[_Probe, ...], text: str) -> float:
    """这些词在 ``text``（``_tight`` 之后）里找到了多少：按分量加权，0～1；没有词时为 0。"""
    total = sum(probe.weight for probe in probes)
    if not probes or not total:
        return 0.0
    found = sum(probe.weight for probe in probes if probe.pattern.search(text))
    return found / total


# 检测项名字里不承载含义的词：禁令、语气、「设置」这类动词
_STOP_PHRASES: tuple[str, ...] = (
    "不允许", "不能", "不得", "不应", "不宜", "禁止", "严禁", "必须", "无须", "无需", "设置", "添加", "插入",
    "出现", "采用", "检查", "是否", "须为", "应为", "须是", "须", "应", "为", "的", "与", "及", "或", "且", "在", "里",
)
# 名字里常见的格式要素词：复合名字（「标题通用字号」）拆出它们，原文里多半就是这些词
_FORMAT_WORDS: tuple[str, ...] = (
    "投标人名称", "企业标识", "人员姓名", "大纲级别", "上边距", "下边距", "左边距", "右边距", "页边距", "页眉", "页脚",
    "页码", "另起一页", "标题", "正文", "图表", "表格", "图片", "图纸", "通用", "字体", "字号", "颜色", "纯黑", "黑色",
    "对齐", "缩进", "行距", "间距", "字符", "目录", "封面", "纸张", "大小", "方向", "加粗", "倾斜", "下划线", "底纹",
    "边框", "水印", "批注", "修订", "痕迹", "空格", "空行", "空白页", "页数", "序号", "编号", "分页", "位置", "身份",
    "信息", "彩色", "符号", "软件", "格式", "连续", "级数", "层级", "级别", "独立", "成册", "章节", "环绕", "居中",
)
_PARENTHETICAL_RE = re.compile(r"[（(][^（）()]*[)）]")
_TERM_SPLIT_RE = re.compile(r"[\s/／、，,;；·・]+")


def keyword_terms_for(name: str) -> tuple[str, ...]:
    """检测项的一个叫法（中文名或别名）里用来找出处的词：去掉禁令与语气词后的各段，再补上其中的格式要素词。"""
    return tuple(group.term for group in _term_groups(name))


def keyword_terms(entry: CatalogEntry) -> tuple[str, ...]:
    """检测项的中文名与别名里用来找出处的词（:func:`keyword_terms_for` 的并集）。"""
    terms: list[str] = []
    for name in (entry.label, *entry.aliases):
        terms.extend(term for term in keyword_terms_for(name) if term not in terms)
    return tuple(terms)


@dataclass(frozen=True)
class _TermGroup:
    """名字里的一个词、它的分量，以及原文里表达同一个意思的几种写法（第一个是词本身）。"""

    term: str
    weight: float
    alternatives: tuple[str, ...]


# 各检测项的词证据，按 (key, 中文名, 别名) 缓存：同一个检测项在几百行上反复要用
_SOURCES_CACHE: dict[tuple[Any, ...], tuple[_Source, ...]] = {}
# 别名的词证据比中文名自己的轻一点：别名叫法多，单个别名对上一半不算强证据
_ALIAS_WEIGHT = 0.8
# 从名字里拆出来的格式要素词，比名字的整段轻
_FORMAT_WORD_WEIGHT = 0.5
# 检测项的叫法与官方原文用词不同的地方：词 → 原文里常见的同义写法
_TERM_SYNONYMS: dict[str, tuple[str, ...]] = {
    "彩色": ("颜色", "彩色内容"), "加色": ("涂色", "颜色"), "涂色": ("加色", "颜色"), "底色": ("背景", "文档背景"),
    "空白页": ("空白",), "修订痕迹": ("修订", "修改痕迹", "删除痕迹", "痕迹"), "删除痕迹": ("修订痕迹", "修订", "痕迹"),
    "电子签章": ("签章", "电子印章"), "签章": ("电子签章", "电子印章", "印章"), "另起一页": ("分页", "分页编排"),
    "纯黑": ("黑色",), "倾斜": ("斜体", "倾斜"), "行距": ("行间距", "间距"), "纸张": ("幅面", "纸张"),
    "符号暗号": ("暗号", "符号"), "按正文口径检测": ("同正文", "与正文相同", "与正文一致"),
    "图表内字体额外设置": ("图表内", "表内文字"),
}


def _term_groups(name: str) -> tuple[_TermGroup, ...]:
    """一个叫法 → 词组：去掉括注、禁令与语气词后按分隔符切开，每段是一组，段里的格式要素词各算一组。"""
    base = _PARENTHETICAL_RE.sub("", name)
    for phrase in _STOP_PHRASES:
        base = base.replace(phrase, " ")
    groups: list[_TermGroup] = []
    for piece in _TERM_SPLIT_RE.split(base):
        if len(piece) < 2 or any(group.term == piece for group in groups):
            continue
        groups.append(_TermGroup(piece, 1.0, (piece, *_TERM_SYNONYMS.get(piece, ()))))
        for word in _FORMAT_WORDS:
            if word in piece and not any(group.term == word for group in groups):
                groups.append(_TermGroup(word, _FORMAT_WORD_WEIGHT, (word, *_TERM_SYNONYMS.get(word, ()))))
    return tuple(groups)


def keyword_sources(entry: CatalogEntry) -> tuple[_Source, ...]:
    """中文名与各个别名各自 → 一份算好的词证据（词、分量、各种写法的归一形式与相邻两字），算一次反复用。

    缓存键带上中文名与别名：同一个 (group_key, item_key) 在不同的目录定义里叫法可能不同（测试用手拼的小目录）。
    """
    cache_key = (entry.key, entry.label, entry.aliases)
    sources = _SOURCES_CACHE.get(cache_key)
    if sources is None:
        sources = tuple(
            _compile_source(groups, 1.0 if index == 0 else _ALIAS_WEIGHT)
            for index, name in enumerate((entry.label, *entry.aliases))
            if (groups := _term_groups(name))
        )
        _SOURCES_CACHE[cache_key] = sources
    return sources


@dataclass(frozen=True)
class _Spelling:
    """一个词的一种写法：归一之后的整段，与它的相邻两字。"""

    folded: str
    pairs: tuple[str, ...]


@dataclass(frozen=True)
class _Word:
    weight: float
    spellings: tuple[_Spelling, ...]


@dataclass(frozen=True)
class _Source:
    """一个叫法（中文名或别名）的词证据。"""

    weight: float
    words: tuple[_Word, ...]
    total: float


def _compile_source(groups: tuple[_TermGroup, ...], weight: float) -> _Source:
    words = []
    for group in groups:
        spellings = []
        for alternative in group.alternatives:
            folded = _tight(alternative)
            if len(folded) >= 2:
                spellings.append(_Spelling(folded, tuple(folded[index:index + 2] for index in range(len(folded) - 1))))
        if spellings:
            words.append(_Word(group.weight, tuple(spellings)))
    return _Source(weight, tuple(words), sum(word.weight for word in words))


def _spelling_score(spellings: tuple[_Spelling, ...], text: str) -> float:
    """一个词在 ``text`` 里对上了多少：某种写法整段出现是 1；否则算它相邻两字出现了多少（「页上边距」对「上边距 2.5」是三分之二）。"""
    best = 0.0
    for spelling in spellings:
        if spelling.folded in text:
            return 1.0
        best = max(best, sum(1 for pair in spelling.pairs if pair in text) / len(spelling.pairs))
    return best


def coverage(sources: tuple[_Source, ...], text: str) -> float:
    """词证据（0～1）：中文名或某个别名的各个词在 ``text``（``_tight`` 之后）里对上了多少，取最像的那个叫法。

    别名叫法多，只拿最像的那个别名算，不被别的别名摊薄；一个词的同义写法对上任何一个都算对上。
    """
    best = 0.0
    for source in sources:
        score = sum(word.weight * _spelling_score(word.spellings, text) for word in source.words) / source.total
        best = max(best, source.weight * score)
    return best


# 说的是检测工具的检查内容、否决情形、评审组织的引文，不是对投标文件提要求的句子：打分时略降
_NON_REQUIREMENT_WHERE_RE = re.compile(r"检测|否决|清标|评审|评分|得分|备注|认定情形|组织")
# 分句的断点（括号内的不断）；「、」不断，枚举留在一起
_CLAUSE_BREAK = "，,；;。"
_CLAUSE_OPEN = "（(［[【「《〔『"
_CLAUSE_CLOSE = "）)］]】」》〕』"
# 收窄到一小段，至少要比整条引文短这么多字，否则不如给整条
_NARROW_MIN_SAVING = 20


def clause_spans(text: str) -> list[tuple[int, int]]:
    """把一段引文按句读切成 (起点, 终点) 的分句（含断点字符）；括号里的句读不算断点。"""
    spans: list[tuple[int, int]] = []
    depth = 0
    start = 0
    for index, char in enumerate(text):
        if char in _CLAUSE_OPEN:
            depth += 1
        elif char in _CLAUSE_CLOSE:
            depth = max(0, depth - 1)
        elif char in _CLAUSE_BREAK and depth == 0:
            spans.append((start, index + 1))
            start = index + 1
    if start < len(text):
        spans.append((start, len(text)))
    return spans


def _narrow(text: str, probes: tuple[_Probe, ...]) -> str | None:
    """取值恰好只落在引文的一个分句里时，返回那个分句；落在几处或哪都没有，返回 None（用整条引文）。"""
    if not probes:
        return None
    spans = clause_spans(text)
    if len(spans) < 2:
        return None
    hits = [
        (start, end)
        for start, end in spans
        if evidence(probes, _tight(text[start:end])) >= 1.0
    ]
    if len(hits) != 1:
        return None
    start, end = hits[0]
    segment = text[start:end].strip(_CLAUSE_BREAK + " ")
    if not segment or len(text) - len(segment) < _NARROW_MIN_SAVING:
        return None
    return segment


def locate_quote(raw: str, entry: CatalogEntry, quotes: tuple[QuoteLine, ...]) -> tuple[str | None, str | None, str]:
    """给表里的一行找出处：``(引文, 位置, 怎么对上的)``。

    每条引文按「值证据 × 2 + 词证据」打分（说的是检测 / 否决 / 评审的引文略降），取最高的一条，同分取先出现的。
    取值全部落在那一条引文里、且恰好只在一个分句里时收窄到那个分句（``QUOTE_SEGMENT``），否则给整条
    （``QUOTE_LINE``）。值证据与词证据都太弱就是对不上：出处留空（``QUOTE_NONE``），不拿不相干的句子凑数。
    """
    if not quotes:
        return None, None, QUOTE_NONE
    probes = value_probes(raw)
    sources = keyword_sources(entry)
    texts = [_tight(line.text) for line in quotes]
    keywords = [text.replace("、", "") for text in texts]
    penalties = [0.6 if _NON_REQUIREMENT_WHERE_RE.search(line.where) else 0.0 for line in quotes]
    best: tuple[float, int] | None = None
    for index, line in enumerate(quotes):
        value = evidence(probes, texts[index])
        keyword = coverage(sources, keywords[index])
        if not (value >= 1.0 or keyword >= 0.5 or (value > 0 and keyword > 0)):
            continue
        score = 2.0 * value + keyword - penalties[index]
        if best is None or score > best[0]:
            best = (score, index)
    if best is None:
        return None, None, QUOTE_NONE
    line = quotes[best[1]]
    segment = _narrow(line.text, probes)
    if segment is not None:
        return segment[:QUOTE_MAX_LENGTH], line.where or None, QUOTE_SEGMENT
    return (line.text[:QUOTE_MAX_LENGTH] or None), line.where or None, QUOTE_LINE


# ---------------------------------------------------------------------------
# 表里的每一行 → 检查项，或未导入（带原因）
# ---------------------------------------------------------------------------


def _same_requirement(first: NormalizedValue, second: NormalizedValue) -> bool:
    """两条取值规范化之后是不是同一个要求。"""
    return first.inherit_from == second.inherit_from and json.dumps(first.value, sort_keys=True, ensure_ascii=False) == json.dumps(
        second.value, sort_keys=True, ensure_ascii=False
    )


def _registrations(meta: dict[str, Any]) -> tuple[Callable[[str, str, str], str], Callable[[str, str, str], str]]:
    """JSON 里登记的「对不上目录」「取值无法规范化」→ 两个查询函数 ``(分组, 检测项, 要求) → 采集时写的原因``。

    先按「分组 + 检测项 + 要求」精确找；找不到（md 表的「要求」在登记之后被改写过）再按「分组 + 检测项」找。
    都没有返回空串。
    """
    unmapped: dict[tuple[str, str, str], str] = {}
    unmapped_by_label: dict[tuple[str, str], str] = {}
    for item in meta.get("unmapped_items") or []:
        if isinstance(item, dict):
            group, label, value = _text(item.get("group")), _text(item.get("label")), _text(item.get("value"))
            unmapped[(group, label, value)] = _text(item.get("reason"))
            unmapped_by_label.setdefault((group, label), _text(item.get("reason")))
    gaps: dict[tuple[str, str, str], str] = {}
    gaps_by_label: dict[tuple[str, str], str] = {}
    for item in meta.get("value_gaps") or []:
        if isinstance(item, dict):
            group, _, label = _text(item.get("item")).partition("|")
            key = (group.strip(), label.strip())
            gaps[(*key, _text(item.get("value")))] = _text(item.get("problem"))
            gaps_by_label.setdefault(key, _text(item.get("problem")))

    def lookup(table: dict[tuple[str, str, str], str], by_label: dict[tuple[str, str], str], group: str, label: str, value: str) -> str:
        return table.get((group, label, value)) or by_label.get((group, label), "")

    return (
        lambda group, label, value: lookup(unmapped, unmapped_by_label, group, label, value),
        lambda group, label, value: lookup(gaps, gaps_by_label, group, label, value),
    )


def classify_rows(
    scheme_id: str,
    table: RuleTable,
    meta: dict[str, Any],
    catalog: SchemeCatalog,
    label_index: Mapping[tuple[str, str], tuple[str, str]],
    specs: Mapping[tuple[str, str], FieldSpec],
    fields: Mapping[tuple[str, str], dict[str, Any]],
    quotes: tuple[QuoteLine, ...],
) -> tuple[list[OfficialItem], list[SkippedRow]]:
    """一条方案的检查项表 → ``(可导入的检查项, 未导入的行)``；表里每一行恰好出现在其中一边。

    行的判定顺序：「等级」列有没有写别的内容 → 对得上目录 → 是不是停用的旧口径项 → 要求留空 → 取值规范化 →
    同一检测项重复 → 出处 → 装成 ``CheckItem``（与发起接口同一套构造，装不出来的不导入）。
    检查项不分等级：装出来的每一条都是废标项（``level='fatal'``、``level_source='scheme'``）。
    """
    registered_unmapped, registered_gap = _registrations(meta)
    items: list[OfficialItem] = []
    skipped: list[SkippedRow] = []
    # 已经收下的检测项 → (行号, 那一行的原文, 规范化结果)
    kept: dict[tuple[str, str], tuple[int, RuleItem, NormalizedValue]] = {}

    def skip(row_no: int, row: RuleItem, reason: str, detail: str, registered: str = "") -> None:
        skipped.append(SkippedRow(row_no, row.group, row.label, row.value, row.level, reason, (detail + (f"；采集登记：{registered}" if registered else "")).strip()))

    for row_no, row in enumerate(table.items, start=1):
        # 检查项表不写「等级」：留空即可；写了只认「废标项」（旧库的四列写法），其余一律不导入——官方方案的检查项不分等级
        if row.level and normalize_level(row.level) != FATAL:
            skip(
                row_no, row, BAD_LEVEL,
                f"「等级」列写的是「{row.level}」：官方方案的检查项不分等级、一律按废标项计，「等级」列不写即可",
            )
            continue
        key = resolve_item(label_index, row.group, row.label)
        if key is None:
            skip(row_no, row, UNMAPPED, "检测项目录里没有对应的检测项", registered_unmapped(row.group, row.label, row.value))
            continue
        entry = catalog.get(*key)
        field = fields.get(key)
        if entry is None or field is None or not is_active_field(field):
            label = str((field or {}).get("label") or row.label)
            skip(row_no, row, LEGACY_ITEM, f"只对得上已停用的旧口径检测项「{label}」，新方案不再往它上面记要求")
            continue
        if not row.value:
            skip(row_no, row, EMPTY, "「要求」留空（这类值多由招标人在招标文件里填），未导入")
            continue
        normalized = normalize_requirement(specs[key], row.value)
        if not normalized.ok:
            skip(
                row_no, row, VALUE_GAP, f"取值「{row.value}」无法规范化：{normalized.error}",
                registered_gap(row.group, row.label, row.value),
            )
            continue
        previous = kept.get(key)
        if previous is not None:
            previous_row, previous_item, previous_value = previous
            if _same_requirement(previous_value, normalized):
                skip(row_no, row, DUPLICATE, f"与第 {previous_row} 行是同一检测项、同一取值，已并入那一行")
            else:
                skip(
                    row_no, row, CONFLICT,
                    f"与第 {previous_row} 行「{previous_item.label}｜{previous_item.value}」对到同一个检测项「{entry.name}」，取值不同；"
                    "只保留了先出现的那一行，请核对后手动处理",
                    registered_unmapped(row.group, row.label, row.value),
                )
            continue
        kept[key] = (row_no, row, normalized)

        quote, where, quote_match = locate_quote(row.value, entry, quotes)
        try:
            check = CheckItem(
                group_key=entry.group_key,
                item_key=entry.item_key,
                group_label=entry.group_label,
                label=entry.label,
                raw=row.value,
                # 检查项不分等级：一律废标项，没有逐行的等级依据与备注
                note=None,
                value=normalized.value,
                display=normalized.display,
                inherit_from=list(normalized.inherit_from) if normalized.inherit_from else None,
                warnings=list(normalized.warnings),
                level=SCHEME_LEVEL,
                level_source=SCHEME_SOURCE,
                enabled=True,
                source=CheckItemSource(kind="official", scheme_id=scheme_id, quote=quote, where=where),
            )
            # 与发起接口同一个检查：机器值要能原样进 JSON 列；提交形态也要过得了 SchemeStartRequest 的校验
            json.dumps(check.value, ensure_ascii=False, allow_nan=False)
            CheckItemInput.model_validate(check.model_dump(include=set(_INPUT_FIELDS)))
        except (ValidationError, ValueError, TypeError):
            skip(row_no, row, TOO_LONG, "要求或出处超出检查项的字段上限，装不成检查项")
            kept.pop(key, None)
            continue
        items.append(OfficialItem(row=row_no, check=check, support_mode=entry.support_mode, quote_match=quote_match))
    # 一条方案最多 MAX_ITEMS 条（SchemeStartRequest 的上限）：多出来的不导入，保证「全量提交能通过」
    for item in items[MAX_ITEMS:]:
        row = table.items[item.row - 1]
        skipped.append(SkippedRow(item.row, row.group, row.label, row.value, row.level, LIMIT, REASON_LABELS[LIMIT]))
    return items[:MAX_ITEMS], sorted(skipped, key=lambda entry: entry.row)


# ---------------------------------------------------------------------------
# 装配：一条方案
# ---------------------------------------------------------------------------

# 发起检查时方案名的上限（SchemeStartRequest.name）
NAME_MAX_LENGTH = 200
_ENTRY_NOTE_RE = re.compile(r"^\*\*录入说明\*\*\s*[：:]\s*")
# md「来源类别」以这些开头的是地市 / 区县文件
_CITY_SOURCE_RE = re.compile(r"^(?:市级|地市|区县|区级|县级)")
# JSON ``admin_level`` 的取值里，这三个算市县文件（省级 / 国家级不算）
PROJECT_LEVEL = "项目层面"
CITY_LEVELS: tuple[str, ...] = ("市级", "区县级", PROJECT_LEVEL)


def _text(value: Any) -> str:
    if value is None:
        return ""
    return value.strip() if isinstance(value, str) else str(value)


def scheme_name(province: str, title: str) -> str:
    """发起检查时的方案名：标题已经以省名开头的用标题，否则在前面补上省名；不超过发起接口的上限。"""
    return (title if title.startswith(province) else f"{province} {title}")[:NAME_MAX_LENGTH]


def _review_notes(meta: dict[str, Any]) -> tuple[ReviewNote, ...]:
    return tuple(
        ReviewNote(what=_text(item.get("what")), detail=_text(item.get("detail")))
        for item in meta.get("needs_review") or []
        if isinstance(item, dict) and (_text(item.get("what")) or _text(item.get("detail")))
    )


def _level_basis(meta: dict[str, Any]) -> tuple[LevelBasis, ...]:
    return tuple(
        LevelBasis(level=str(item.get("level") or ""), quote=_text(item.get("quote")), where=_text(item.get("where")))
        for item in meta.get("level_basis") or []
        if isinstance(item, dict) and _text(item.get("quote"))
    )


def build_scheme(
    table: RuleTable,
    meta: dict[str, Any],
    *,
    province: str,
    seq: int,
    collected_at: str,
    missing_files: tuple[MissingFile, ...],
    catalog: SchemeCatalog,
    label_index: Mapping[tuple[str, str], tuple[str, str]],
    specs: Mapping[tuple[str, str], FieldSpec],
    fields: Mapping[tuple[str, str], dict[str, Any]],
    quotes: tuple[QuoteLine, ...],
) -> tuple[OfficialScheme | None, ExcludedScheme | None]:
    """md 里的一条方案 + JSON 里它的元数据 → 可选的方案，或被排除的方案（带原因）。二者恰返回其一。"""
    scheme_id = table.scheme_id
    status = _text(meta.get("status"))
    title = _text(meta.get("title"))
    reasons: list[str] = []
    if status not in LOADABLE_STATUSES:
        reasons.append(f"采集状态为「{status or '未写'}」")
    if not table.items:
        reasons.append("没有检查项（原文没有可对着文档检查的要求）")
    items: list[OfficialItem] = []
    skipped: list[SkippedRow] = []
    if not reasons:
        items, skipped = classify_rows(scheme_id, table, meta, catalog, label_index, specs, fields, quotes)
        if not items:
            counts = Counter(entry.reason for entry in skipped)
            breakdown = "、".join(f"{REASON_LABELS[reason]} {count} 行" for reason, count in sorted(counts.items()))
            reasons.append(f"没有可导入的检查项（未导入 {len(skipped)} 行：{breakdown}）")
    if reasons:
        return None, ExcludedScheme(scheme_id, province, title, status, len(table.items), tuple(reasons))
    source_kind = parse_meta_line(table.meta).get("来源类别", "")
    # 市县方案的可选字段：首轮的省级方案没有，缺失或 null 都是空串
    admin_level, region = _text(meta.get("admin_level")), _text(meta.get("region"))
    scheme = OfficialScheme(
        id=scheme_id,
        province=province,
        seq=seq,
        title=title,
        name=scheme_name(province, title),
        doc_no=_text(meta.get("doc_no")),
        issuer=_text(meta.get("issuer")),
        published_on=_text(meta.get("published_on")),
        effective_on=_text(meta.get("effective_on")),
        valid_until=_text(meta.get("valid_until")),
        scope=_text(meta.get("scope")),
        draft=bool(meta.get("draft")),
        status=status,
        source_kind=source_kind,
        is_city=bool(_CITY_SOURCE_RE.match(source_kind)) or admin_level in CITY_LEVELS,
        text_kind=_text(meta.get("text_kind")),
        source_url=_text(meta.get("source_url")),
        collected_at=collected_at,
        entry_note=_ENTRY_NOTE_RE.sub("", table.note).strip(),
        notes=_text(meta.get("notes")),
        items=tuple(items),
        skipped=tuple(skipped),
        level_basis=_level_basis(meta),
        needs_review=_review_notes(meta),
        quotes=quotes,
        missing_files=missing_files,
        admin_level=admin_level,
        region=region,
    )
    return scheme, None


# ---------------------------------------------------------------------------
# 装配：一个省 / 整个库
# ---------------------------------------------------------------------------


def _load_schema(path: Path) -> dict[str, Any]:
    try:
        return load_schema(path)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise OfficialSchemeLibraryError(f"检测项目录读不出来（{path.name}）：{exc}") from exc


def load_province(
    md_path: Path,
    json_path: Path,
    *,
    catalog: SchemeCatalog,
    label_index: Mapping[tuple[str, str], tuple[str, str]],
    specs: Mapping[tuple[str, str], FieldSpec],
    fields: Mapping[tuple[str, str], dict[str, Any]],
) -> tuple[list[OfficialScheme], list[ExcludedScheme], int, str]:
    """一个省的 ``rules_md/<省>.md`` 与 ``sources/<省>.json`` → ``(可选的方案, 被排除的方案, 省份序号, 整体采集状态)``。

    两边对不上（方案 id 集合不同、条数不同、表里有解析不出来的行、JSON 写坏）直接抛错——这条方案的每一行没法都有去向。
    """
    province = md_path.stem
    try:
        text = md_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise OfficialSchemeLibraryError(f"rules_md/{md_path.name} 读不出来：{exc}") from exc
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OfficialSchemeLibraryError(f"sources/{json_path.name} 读不出合法 JSON：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("schemes"), list):
        raise OfficialSchemeLibraryError(f"sources/{json_path.name} 缺 schemes 列表")
    if _text(data.get("province")) != province:
        raise OfficialSchemeLibraryError(f"sources/{json_path.name} 的 province 是「{data.get('province')}」，与文件名不一致")
    try:
        seq = int(data.get("seq"))
    except (TypeError, ValueError) as exc:
        raise OfficialSchemeLibraryError(f"sources/{json_path.name} 的 seq 不是整数") from exc
    metas: dict[str, dict[str, Any]] = {}
    for meta in data["schemes"]:
        scheme_id = _text(meta.get("id")) if isinstance(meta, dict) else ""
        if not _SCHEME_ID_RE.fullmatch(scheme_id):
            raise OfficialSchemeLibraryError(f"sources/{json_path.name} 里的方案 id「{scheme_id}」不是「两位序号-子序号」")
        if scheme_id in metas:
            raise OfficialSchemeLibraryError(f"sources/{json_path.name} 里方案 id 重复：{scheme_id}")
        metas[scheme_id] = meta
    quotes = parse_quote_lines(text)
    missing_files = tuple(
        MissingFile(what=_text(item.get("what_is_missing")), problem=_text(item.get("problem")))
        for item in data.get("unresolved") or []
        if isinstance(item, dict) and _text(item.get("what_is_missing"))
    )
    schemes: list[OfficialScheme] = []
    excluded: list[ExcludedScheme] = []
    tables = parse_rules_markdown(text, province)
    for table in tables:
        scheme_id = table.scheme_id
        if not _SCHEME_ID_RE.fullmatch(scheme_id):
            raise OfficialSchemeLibraryError(f"rules_md/{md_path.name} 的二级标题不是「编号 标题」的写法：{table.title[:40]}")
        if scheme_id.split("-")[0] != f"{seq:02d}":
            raise OfficialSchemeLibraryError(
                f"rules_md/{md_path.name} 的方案 {scheme_id}：省份序号与 sources JSON 的 seq（{seq}）不一致"
            )
        if scheme_id not in metas:
            raise OfficialSchemeLibraryError(f"rules_md/{md_path.name} 里的方案 {scheme_id} 在 sources JSON 里没有")
        meta = metas[scheme_id]
        if table.unparsed:
            raise OfficialSchemeLibraryError(
                f"方案 {scheme_id} 的检查项表有 {len(table.unparsed)} 行解析不出来，例如：{table.unparsed[0][:60]}"
            )
        item_count = meta.get("item_count")
        if not isinstance(item_count, int) or item_count != len(table.items):
            raise OfficialSchemeLibraryError(f"方案 {scheme_id} 的 item_count 是 {item_count!r}，md 表里是 {len(table.items)} 行")
        scheme, dropped = build_scheme(
            table, meta, province=province, seq=seq, collected_at=_text(data.get("collected_at")), missing_files=missing_files,
            catalog=catalog, label_index=label_index, specs=specs, fields=fields, quotes=quotes.get(table.title, ()),
        )
        if scheme is not None:
            schemes.append(scheme)
        if dropped is not None:
            excluded.append(dropped)
    stray = [scheme_id for scheme_id in metas if scheme_id not in {table.scheme_id for table in tables}]
    if stray:
        raise OfficialSchemeLibraryError(f"sources/{json_path.name} 里的方案 {', '.join(stray)} 在 rules_md/{md_path.name} 里没有")
    return schemes, excluded, seq, _text(data.get("overall_status"))


def build_library(directory: Path | str, schema: Mapping[str, Any]) -> OfficialSchemeLibrary:
    """官方方案库目录 + 检测项目录 schema → 装载结果。纯函数、纯读；库写坏了抛 ``OfficialSchemeLibraryError``。"""
    root = Path(directory)
    rules_dir = root / "rules_md"
    if not rules_dir.is_dir():
        raise OfficialSchemeLibraryError(f"官方方案库目录不存在：{rules_dir}")
    try:
        catalog = build_catalog(schema)
        label_index = build_label_index(schema)
        specs = schema_specs(schema)
        fields = {
            (group_key, field["key"]): field
            for group_key, section in schema["rule_schema"].items()
            for field in section["fields"]
        }
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise OfficialSchemeLibraryError(f"检测项目录写坏了：{exc}") from exc
    schemes: list[OfficialScheme] = []
    excluded: list[ExcludedScheme] = []
    province_rows: dict[str, tuple[int, str]] = {}
    first_seen: dict[str, str] = {}
    for md_path in sorted(rules_dir.glob("*.md")):
        loaded, dropped, seq, status = load_province(
            md_path, root / "sources" / f"{md_path.stem}.json", catalog=catalog, label_index=label_index, specs=specs, fields=fields
        )
        province_rows[md_path.stem] = (seq, status)
        excluded.extend(dropped)
        for scheme in loaded:
            if scheme.id in first_seen:
                raise OfficialSchemeLibraryError(
                    f"方案 id 必须全库唯一：{scheme.id} 同时出现在 {first_seen[scheme.id]} 与 {scheme.province}"
                )
            first_seen[scheme.id] = scheme.province
            schemes.append(scheme)
    schemes.sort(key=lambda scheme: (scheme.seq, _scheme_sort_key(scheme.id)))
    provinces = tuple(
        OfficialProvince(
            province=name, seq=seq, status=status, scheme_count=sum(1 for scheme in schemes if scheme.province == name),
            import_count=sum(scheme.import_count for scheme in schemes if scheme.province == name),
        )
        for name, (seq, status) in sorted(province_rows.items(), key=lambda pair: (pair[1][0], pair[0]))
        if any(scheme.province == name for scheme in schemes)
    )
    return OfficialSchemeLibrary(
        directory=root,
        provinces=provinces,
        schemes=tuple(schemes),
        excluded=tuple(sorted(excluded, key=lambda entry: _scheme_sort_key(entry.id))),
        by_id={scheme.id: scheme for scheme in schemes},
    )


# ---------------------------------------------------------------------------
# 缓存：目录里任何一个文件改了（修改时间或大小变了、增删了文件）就重新装载
# ---------------------------------------------------------------------------

_cache: dict[str, tuple[Any, OfficialSchemeLibrary]] = {}
_lock = threading.Lock()


def directory_signature(root: Path, *extra: Path) -> tuple[Any, ...]:
    """库目录的指纹：``rules_md/*.md``、``sources/*.json``、两个目录本身与检测项目录文件，各记 (路径, 修改时间, 大小)。

    只 stat 不读内容。目录不存在时返回空指纹（随后的装载会报「目录不存在」，不进缓存）。
    """
    stamps: list[Any] = []
    for path in (root / "rules_md", root / "sources", *extra):
        try:
            stat = path.stat()
        except OSError:
            stamps.append((path.name, None, None))
            continue
        stamps.append((path.name, stat.st_mtime_ns, stat.st_size))
    for folder, pattern in ((root / "rules_md", "*.md"), (root / "sources", "*.json")):
        files = sorted(folder.glob(pattern)) if folder.is_dir() else []
        for path in files:
            try:
                stat = path.stat()
            except OSError:
                stamps.append((path.name, None, None))
                continue
            stamps.append((path.name, stat.st_mtime_ns, stat.st_size))
    return tuple(stamps)


def load_library(
    directory: Path | str = LIBRARY_DIR, *, schema_path: Path | str = SCHEMA_PATH
) -> OfficialSchemeLibrary:
    """读官方方案库并建成可选方案；按目录指纹缓存，文件没变就不重复解析。

    目录缺失、JSON 写坏、方案 id 重复等一律抛 ``OfficialSchemeLibraryError``（接口层转成可读的 503），不缓存失败——
    文件补上后下一次请求就能恢复。
    """
    root = Path(directory)
    with _lock:
        signature = directory_signature(root, Path(schema_path))
        cached = _cache.get(str(root))
        if cached is not None and cached[0] == signature:
            return cached[1]
        library = build_library(root, _load_schema(Path(schema_path)))
        _cache.clear()
        _cache[str(root)] = (signature, library)
        return library


def clear_cache() -> None:
    """清掉缓存（测试与核对脚本用）。"""
    with _lock:
        _cache.clear()
