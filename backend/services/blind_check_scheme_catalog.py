"""粘贴解析与编辑校验用的检测项目录（doc/workspace/49-blind-check-web-scheme.md §4.2 / §4.8，任务 05）。

任务 02 的 ``blind_check_catalog`` 把模板库 schema 变成目录行；这里在它之上再包一层**只读视图**，
三处用：粘贴解析（提示词里的目录、模型结果对目录）、编辑校验（取值规范化）、前端
（「添加检查项」的选项、「能否自动检查」）。只读文件、不碰数据库，读取结果按文件修改时间缓存；
文件路径沿用任务 02 的 ``DEFAULT_SCHEMA_PATH``（任务 34 起指向官方方案库的 ``catalog/platform_rule_schema.json``）。

与任务 02 的两处不同：

* 旧口径 / 隐藏的字段（``legacy`` / ``hidden``，名字带「（旧」的）不进这份目录——模型和用户
  都不该把要求对到它们上（「西文跟随中文字体（旧）」这类已有替代项）。
* 目录里的默认等级「关闭」（off）不是检查项等级，按 normal 记。

另：分组名除了中文名与 key，也认几个常见的简写（「其他」= 其他检查、「内容」= 内容检查）——
模型常把分组名写短；只在分组这一层放宽，检测项仍须在该分组里对得上。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.services.blind_check_catalog import (
    DEFAULT_SCHEMA_PATH,
    GROUP_LABELS,
    build_label_index,
    classify_support_mode,
    load_schema,
    resolve_item,
    schema_specs,
)
from backend.schemas.blind_check_scheme import CatalogGroup, CatalogItem, CatalogOption, SchemeCatalogResponse
from backend.services.blind_check_values import FATAL, NORMAL, FieldSpec, INFO, normalize_level

# 模板库字段上表示「不要再用这个字段」的标记
_EXCLUDE_FLAGS = ("legacy", "hidden")
_LEGACY_LABEL_MARK = "（旧"
_CHECK_ITEM_LEVELS = (FATAL, NORMAL, INFO)
# 分组名的常见简写 → group_key
_GROUP_SHORTHANDS: dict[str, str] = {
    "其他": "other",
    "内容": "content",
    "页面": "pagesetup",
    "版面": "pagesetup",
    "版式": "pagesetup",
}


@dataclass(frozen=True)
class CatalogEntry:
    """目录里的一个检测项：身份、名称、取值定义、默认等级、判定方式。"""

    group_key: str
    group_label: str
    item_key: str
    label: str
    aliases: tuple[str, ...]
    field_type: str
    unit: str | None
    # [(value, label), ...]
    options: tuple[tuple[Any, str], ...]
    help: str | None
    # fatal / normal / info
    default_level: str
    support_mode: str
    spec: FieldSpec

    @property
    def key(self) -> tuple[str, str]:
        return (self.group_key, self.item_key)

    @property
    def name(self) -> str:
        """给人看的名字：「页面设置 · 页上边距」。"""
        return f"{self.group_label} · {self.label}"


@dataclass(frozen=True)
class SchemeCatalog:
    """一份只读的检测项目录（``build_catalog`` 的产物）。"""

    # 目录顺序
    entries: tuple[CatalogEntry, ...]
    # [(group_key, group_label), ...]，目录顺序
    groups: tuple[tuple[str, str], ...]
    by_key: dict[tuple[str, str], CatalogEntry]
    # (分组中文名或 key, 检测项中文名或别名) → key；与任务 02 的 build_label_index 同口径
    label_index: dict[tuple[str, str], tuple[str, str]]
    # 中文名去掉尾部的括注之后的索引：(分组, 「附表/附图标题对齐方式」) → key。
    # 模板库里不少中文名带「（同正文）」「（旧）」这类尾巴，模型和用户常把尾巴省掉；
    # 去掉尾巴后在分组内唯一的才进索引。
    plain_label_index: dict[tuple[str, str], tuple[str, str]]

    def get(self, group_key: str, item_key: str) -> CatalogEntry | None:
        """按 key 取（不计空白、不分大小写、全半角不分）；找不到返回 None。"""
        entry = self.by_key.get((group_key, item_key))
        if entry is None:
            entry = self.by_key.get((_fold(group_key), _fold(item_key)))
        return entry

    def resolve(self, group: str, label: str) -> CatalogEntry | None:
        """「分组 + 检测项」→ 目录项；两侧都认中文名、别名与 key（不计空白、不分大小写、全半角不分）。

        只在分组内找（任务 02 的口径）：跨组猜错比认不出更糟。分组名另认几个常见简写
        （「其他」→ 其他检查）；检测项的中文名可以不带尾部的括注（「附表/附图标题对齐方式」）。
        对不上返回 None。
        """
        if not group or not label:
            return None
        entry = self.get(group, label)
        if entry is not None:
            return entry
        group_names = [group]
        shorthand = _GROUP_SHORTHANDS.get(_fold(group))
        if shorthand:
            group_names.append(shorthand)
        for group_name in group_names:
            key = resolve_item(self.label_index, group_name, label)
            if key is None:
                key = self.plain_label_index.get((_fold(group_name), _fold(label)))
            if key and key in self.by_key:
                return self.by_key[key]
        return None

    def default_level(self, group_key: str, item_key: str) -> str:
        entry = self.get(group_key, item_key)
        return entry.default_level if entry else NORMAL


def _fold(text: str) -> str:
    """key 的归一：去空白、全角转半角、不分大小写（与任务 02 ``_lookup_key`` 同口径）。"""
    return "".join(unicodedata.normalize("NFKC", text or "").split()).casefold()


def is_active_field(field: dict[str, Any]) -> bool:
    """模板库字段是否还在用：带 legacy / hidden 标记、或名字带「（旧」的都不在。"""
    return not any(field.get(flag) for flag in _EXCLUDE_FLAGS) and _LEGACY_LABEL_MARK not in (field.get("label") or "")


def active_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """去掉不在用的字段后的 schema（只换 rule_schema，其余原样）；给任务 02 的索引 / 取值定义函数用。"""
    rule_schema = {
        group_key: {**section, "fields": [field for field in section["fields"] if is_active_field(field)]}
        for group_key, section in schema["rule_schema"].items()
    }
    return {**schema, "rule_schema": rule_schema}


def build_catalog(schema: dict[str, Any]) -> SchemeCatalog:
    """模板库 schema → 只读目录（纯函数）。"""
    kept = active_schema(schema)
    label_index = build_label_index(kept)
    specs = schema_specs(kept)
    entries: list[CatalogEntry] = []
    groups: list[tuple[str, str]] = []
    for group_key, section in kept["rule_schema"].items():
        if not section["fields"]:
            continue
        group_label = section.get("label") or GROUP_LABELS.get(group_key, "")
        groups.append((group_key, group_label))
        for field in section["fields"]:
            entries.append(
                CatalogEntry(
                    group_key=group_key,
                    group_label=group_label,
                    item_key=field["key"],
                    label=field["label"],
                    aliases=tuple(field.get("alias") or ()),
                    field_type=field["type"],
                    unit=field.get("unit"),
                    options=tuple((option[0], option[1]) for option in (field.get("options") or ())),
                    help=field.get("help"),
                    default_level=_default_level(field.get("level")),
                    support_mode=classify_support_mode(field["key"]),
                    spec=specs[(group_key, field["key"])],
                )
            )
    return SchemeCatalog(
        entries=tuple(entries),
        groups=tuple(groups),
        by_key={entry.key: entry for entry in entries},
        label_index=label_index,
        plain_label_index=_build_plain_label_index(entries),
    )


def _build_plain_label_index(entries: list[CatalogEntry]) -> dict[tuple[str, str], tuple[str, str]]:
    """中文名去掉尾部括注后的索引；去掉后在分组内指向多个检测项的不收（认不出好过认错）。"""
    targets: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for entry in entries:
        bare = _LABEL_SUFFIX_RE.sub("", entry.label).strip()
        if not bare or bare == entry.label:
            continue
        for group_name in (entry.group_key, entry.group_label):
            targets.setdefault((_fold(group_name), _fold(bare)), set()).add(entry.key)
    return {name: next(iter(keys)) for name, keys in targets.items() if len(keys) == 1}


# 中文名尾部的括注：「附表/附图标题对齐方式（同正文）」「西文字体跟随中文字体（旧口径）」
_LABEL_SUFFIX_RE = re.compile(r"[（(][^（）()]*[)）]\s*$")


def _default_level(level: Any) -> str:
    """模板库字段的等级 → 检查项默认等级：fatal / normal / info 原样；「关闭」或认不出的按 normal。"""
    code = normalize_level(level)
    return code if code in _CHECK_ITEM_LEVELS else NORMAL


# 按文件修改时间缓存，文件没变就不重复解析
_cache: dict[tuple[str, int, int], SchemeCatalog] = {}


def load_catalog(path: Path | str = DEFAULT_SCHEMA_PATH) -> SchemeCatalog:
    """读检测项目录定义文件并建成目录（``DEFAULT_SCHEMA_PATH`` 是任务 02 的默认路径，在官方方案库的 ``catalog/`` 下）。"""
    resolved = Path(path)
    stat = resolved.stat()
    cache_key = (str(resolved), stat.st_mtime_ns, stat.st_size)
    cached = _cache.get(cache_key)
    if cached is None:
        cached = build_catalog(load_schema(resolved))
        _cache.clear()
        _cache[cache_key] = cached
    return cached


def catalog_response(catalog: SchemeCatalog) -> SchemeCatalogResponse:
    """目录 → 接口响应（按分组聚齐，保持目录顺序）。"""
    groups: dict[tuple[str, str], list[CatalogItem]] = {group: [] for group in catalog.groups}
    for entry in catalog.entries:
        groups[(entry.group_key, entry.group_label)].append(
            CatalogItem(
                group_key=entry.group_key,
                group_label=entry.group_label,
                item_key=entry.item_key,
                label=entry.label,
                aliases=list(entry.aliases),
                field_type=entry.field_type,
                unit=entry.unit,
                options=None if not entry.options else [CatalogOption(value=value, label=label) for value, label in entry.options],
                default_level=entry.default_level,  # type: ignore[arg-type]
                support_mode=entry.support_mode,  # type: ignore[arg-type]
                help=entry.help,
            )
        )
    return SchemeCatalogResponse(
        groups=[CatalogGroup(key=key, label=label, items=groups[(key, label)]) for key, label in catalog.groups]
    )
