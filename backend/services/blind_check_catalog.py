"""暗标检测项目录：从模板库 schema 构建目录行并幂等入库（doc/workspace/49-blind-check-web-scheme.md §4.1，任务 02）。

检测项目录的定义 = 官方方案库 ``docs/blind_check_rules/catalog/platform_rule_schema.json`` 的
``rule_schema``：8 个分组、共 214 个字段（下文仍叫它「模板库 schema」；来源与改动见该目录的
README）。``build_catalog_rows`` 把它变成 ``blind_check_item_catalog`` 的行（纯函数，
不碰数据库，可直接单测）；入库走 ``upsert_catalog_rows``（按 group_key + item_key 幂等，
``implemented`` 只在显式 reset 时才改回 false）。命令行入口是
``backend/scripts/import_blind_check_catalog.py``。

「支持方式」按 item_key 分层，口径与 49 号 §三对模板库 4,387 个实例的复算一致：
读 docx 即可判定的归 deterministic，其余按判定手段归 heuristic / semantic / image / layout。
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import Insert, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models import BlindCheckItemCatalog
from backend.models.blind_check_task import BILLING_FREE, BILLING_PAID
from backend.services.blind_check_values import LEVEL_CODES, FieldSpec

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DETERMINISTIC = "deterministic"
HEURISTIC = "heuristic"
SEMANTIC = "semantic"
IMAGE = "image"
LAYOUT = "layout"
SUPPORT_MODES: tuple[str, ...] = (DETERMINISTIC, HEURISTIC, SEMANTIC, IMAGE, LAYOUT)

# 要看排版结果（页数、空白页、每页行数、每行字符数）才能判的
LAYOUT_ITEM_KEYS = frozenset(
    {"no_blank_page", "max_pages", "back_cover_blank", "cover_blank", "page_num_continuous", "lines_per_page", "chars_per_line"}
)
# 要看图片像素的
IMAGE_ITEM_KEYS = frozenset({"check_image_color", "check_image_logo"})
# 要靠语义研判的。「额外敏感关键词」（extra_keywords）按文字匹配就能判、不调模型（任务 19），
# 2026-12-18 起归确定性——留在语义类会让只含它的方案白白过一道余额预检
SEMANTIC_ITEM_KEYS = frozenset({"no_bidder_name", "no_cipher_mark"})
# 读 docx 能拿到线索、但要靠启发式规则的
HEURISTIC_ITEM_KEYS = frozenset(
    {
        "check_body_number", "no_interline", "no_special_punct", "chinese_punct_only", "no_fullwidth_alnum",
        "cover_font", "cover_size", "cover_color", "cover_align", "cover_valign", "cover_no_page_number", "cover_no_spaces", "no_cover",
    }
)

# 分组 key → 分组中文名（与模板库的 groups / dimensions 一致）
GROUP_LABELS: dict[str, str] = {
    "pagesetup": "页面设置",
    "toc": "目录",
    "heading": "标题",
    "body": "正文",
    "paragraph": "段落",
    "figure": "图表",
    "content": "内容检查",
    "other": "其他检查",
}
FIELD_TYPES: tuple[str, ...] = ("select", "num", "check", "font", "textarea")

# 模板库字段里有对应列的属性；其余的（help、空值口径、单位选项……）原样进 extra
_COLUMN_FIELDS = frozenset({"key", "label", "type", "unit", "level", "default", "options", "alias"})
# 官方方案库（按官方链接采集，docs/blind_check_rules/README.md）：catalog/ 放检测项目录的定义，
# rules_md/ 放各省方案的检查项表（取值规范化的语料回归用）
_LIBRARY_DIR = Path(__file__).resolve().parents[2] / "docs" / "blind_check_rules"
DEFAULT_SCHEMA_PATH = _LIBRARY_DIR / "catalog" / "platform_rule_schema.json"
DEFAULT_RULES_MD_DIR = _LIBRARY_DIR / "rules_md"


def classify_support_mode(item_key: str) -> str:
    """检测项按什么方式判定；四类之外的都算读 docx 即可判定。"""
    if item_key in LAYOUT_ITEM_KEYS:
        return LAYOUT
    if item_key in IMAGE_ITEM_KEYS:
        return IMAGE
    if item_key in SEMANTIC_ITEM_KEYS:
        return SEMANTIC
    if item_key in HEURISTIC_ITEM_KEYS:
        return HEURISTIC
    return DETERMINISTIC


# 方案化流程里不产生模型 / OCR 用量的判定方式（任务 35，49 号文档 §二 决定 8 / 9）：启用的检查项全是这几类时，
# 这次检查免费——发起不做余额预检、零用量结算不落流水。semantic 要用模型、image 要用 OCR，不免费。
# 前端有一份同值的常量（frontend/src/api/blindCheck.ts SCHEME_FREE_SUPPORT_MODES），改这里要一起改。
FREE_SUPPORT_MODES: frozenset[str] = frozenset({DETERMINISTIC, HEURISTIC, LAYOUT})


def is_free_support_mode(mode: Any) -> bool:
    """这种判定方式是否不产生用量。缺失（None）、不是字符串或不认识的值一律按「不免费」处理。"""
    return isinstance(mode, str) and mode in FREE_SUPPORT_MODES


def scheme_billing_mode(modes: Iterable[Any]) -> str:
    """启用的检查项的判定方式 → 这次检查的计费方式（方案快照 ``billing.mode``）。

    全部属于 :data:`FREE_SUPPORT_MODES` 才是 ``free``；出现任何缺失 / 不认识的值、或一条启用的检查项都没有，
    都是 ``paid``（保守：判不准就照旧预检余额）。
    """
    seen = False
    for mode in modes:
        seen = True
        if not is_free_support_mode(mode):
            return BILLING_PAID
    return BILLING_FREE if seen else BILLING_PAID


# ---------------------------------------------------------------------------
# 目录行（纯函数）
# ---------------------------------------------------------------------------


def load_schema(path: Path | str = DEFAULT_SCHEMA_PATH) -> dict[str, Any]:
    """读模板库 schema 文件。"""
    schema = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(schema.get("rule_schema"), dict):
        raise ValueError(f"模板库 schema 缺少 rule_schema：{path}")
    return schema


def build_catalog_rows(schema: Mapping[str, Any]) -> list[dict[str, Any]]:
    """模板库 ``rule_schema`` → 目录行，一个字段一行；键与 :class:`BlindCheckItemCatalog` 的列一致。

    模板库写坏了（缺 key / 中文名、类型或等级不认识、选项不是「值, 名称」成对、同一分组内 key 重复）
    直接抛 ValueError——目录是检查的依据，不带病导入。
    """
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for group_key, section in schema["rule_schema"].items():
        group_label = section.get("label") or GROUP_LABELS.get(group_key, "")
        for field in section["fields"]:
            row = _catalog_row(schema, group_key, group_label, field)
            identity = (group_key, row["item_key"])
            if identity in seen:
                raise ValueError(f"模板库里 (group_key, item_key) 重复：{group_key}.{row['item_key']}")
            seen.add(identity)
            rows.append(row)
    return rows


def _catalog_row(schema: Mapping[str, Any], group_key: str, group_label: str, field: Mapping[str, Any]) -> dict[str, Any]:
    item_key, label = field.get("key"), field.get("label")
    if not item_key or not label:
        raise ValueError(f"模板库字段缺 key 或 label：{group_key}.{item_key}")
    where = f"{group_key}.{item_key}"
    field_type, level = field.get("type"), field.get("level")
    if field_type not in FIELD_TYPES:
        raise ValueError(f"未知的字段类型「{field_type}」（{where}）")
    if level not in LEVEL_CODES:
        raise ValueError(f"未知的等级「{level}」（{where}）")
    aliases = field.get("alias")
    if aliases is not None and not (isinstance(aliases, list) and all(isinstance(alias, str) for alias in aliases)):
        raise ValueError(f"alias 应是字符串列表（{where}）")
    extra = {name: value for name, value in field.items() if name not in _COLUMN_FIELDS}
    extra["group_label"] = group_label
    extra["rules_version"] = schema.get("rules_version")
    extra["schema_fetched_at"] = schema.get("fetched_at")
    default = field.get("default")
    return {
        "group_key": group_key,
        "item_key": item_key,
        "label": label,
        "field_type": field_type,
        "unit": field.get("unit"),
        "default_level": level,
        "default_value": None if default is None else json.dumps(default, ensure_ascii=False),
        "options": _option_pairs(field.get("options"), where),
        "aliases": aliases,
        "support_mode": classify_support_mode(item_key),
        "extra": extra,
    }


def _option_pairs(options: Any, where: str) -> list[list[Any]] | None:
    """选项 [[value, label], ...]：原样保留，只校验每个选项都是「值, 名称」两项。"""
    if options is None:
        return None
    if not isinstance(options, list) or not all(isinstance(option, (list, tuple)) and len(option) == 2 for option in options):
        raise ValueError(f"options 应是 [[value, label], ...]（{where}）")
    return [[option[0], option[1]] for option in options]


# ---------------------------------------------------------------------------
# 取值定义与名称索引（给取值规范化、粘贴要求解析用）
# ---------------------------------------------------------------------------


def field_spec(group_key: str, field: Mapping[str, Any]) -> FieldSpec:
    """模板库 schema 里的一个字段 → 取值定义。"""
    return FieldSpec(
        group_key=group_key,
        item_key=field["key"],
        field_type=field["type"],
        unit=field.get("unit"),
        options=tuple((option[0], option[1]) for option in _option_pairs(field.get("options"), f"{group_key}.{field['key']}") or ()),
        empty_value=field.get("empty_value"),
        empty_label=field.get("empty_label"),
    )


def spec_from_row(row: Any) -> FieldSpec:
    """目录行 → 取值定义；``row`` 可以是 ORM 对象，也可以是 ``build_catalog_rows`` 的产物。"""
    get = row.get if isinstance(row, Mapping) else lambda name: getattr(row, name)
    extra = get("extra") or {}
    return FieldSpec(
        group_key=get("group_key"),
        item_key=get("item_key"),
        field_type=get("field_type"),
        unit=get("unit"),
        options=tuple((option[0], option[1]) for option in get("options") or ()),
        empty_value=extra.get("empty_value"),
        empty_label=extra.get("empty_label"),
    )


def schema_specs(schema: Mapping[str, Any]) -> dict[tuple[str, str], FieldSpec]:
    """整个模板库 schema → {(group_key, item_key): 取值定义}。"""
    return {
        (group_key, field["key"]): field_spec(group_key, field)
        for group_key, section in schema["rule_schema"].items()
        for field in section["fields"]
    }


def build_label_index(schema: Mapping[str, Any]) -> dict[tuple[str, str], tuple[str, str]]:
    """(分组中文名或 key, 检测项中文名或别名) → (group_key, item_key)。

    查的时候两侧都过 :func:`_lookup_key`（不计空白、不分大小写、全角半角不分）。
    同一个名字可能是别的检测项的别名（「标题字符间距」既是「标题字符间距」的中文名，
    又是「禁止自定义字符间距/缩放」的别名）：检测项自己的中文名优先；
    一个别名指向同组多个检测项的（「段落前后不」「图表内字体」）认不出，不进索引。
    """
    labels: dict[tuple[str, str], tuple[str, str]] = {}
    aliases: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for group_key, section in schema["rule_schema"].items():
        group_names = {_lookup_key(group_key), _lookup_key(section.get("label") or "")}
        for field in section["fields"]:
            identity = (group_key, field["key"])
            for group_name in group_names:
                labels[(group_name, _lookup_key(field["label"]))] = identity
                for alias in field.get("alias") or []:
                    aliases.setdefault((group_name, _lookup_key(alias)), set()).add(identity)
    index = {name: next(iter(targets)) for name, targets in aliases.items() if len(targets) == 1}
    index.update(labels)
    return index


def resolve_item(
    index: Mapping[tuple[str, str], tuple[str, str]], group: str, label: str
) -> tuple[str, str] | None:
    """「分组 + 检测项」→ (group_key, item_key)；对不上返回 None。

    只在分组内找：同一个名字在不同分组可能是不同的检测项（「标题字体」在标题组是
    标题通用字体，在图表组是题注字体），跨组猜错比认不出更糟。
    """
    return index.get((_lookup_key(group), _lookup_key(label)))


def _lookup_key(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split()).casefold()


# ---------------------------------------------------------------------------
# 入库
# ---------------------------------------------------------------------------

# 重新导入时按最新定义覆盖的列；implemented / created_at 不在其中
_REFRESHED_COLUMNS = (
    "label", "field_type", "unit", "default_level", "default_value", "options", "aliases", "support_mode", "extra",
)


def build_upsert_statement(rows: Sequence[Mapping[str, Any]], *, reset_implemented: bool = False) -> Insert:
    """按 (group_key, item_key) 冲突则更新；``implemented`` 只在 reset_implemented 时才写回 false。

    新插入的行一律未实现（VALUES 里显式写 false）；冲突的行走 SET，默认不含 implemented。
    须经 ``AsyncSession.execute`` 执行——ORM 批量插入路径才会给 id / 双审计列求默认值。
    """
    values = [{**row, "implemented": False} for row in rows]
    statement = pg_insert(BlindCheckItemCatalog).values(values)
    refreshed = {column: getattr(statement.excluded, column) for column in _REFRESHED_COLUMNS}
    refreshed["updated_at"] = func.now()  # Core 层 upsert 不经过 ORM，updated_at 的 onupdate 不会触发
    if reset_implemented:
        refreshed["implemented"] = False
    return statement.on_conflict_do_update(index_elements=["group_key", "item_key"], set_=refreshed)


async def upsert_catalog_rows(
    session: AsyncSession, rows: Sequence[Mapping[str, Any]], *, reset_implemented: bool = False
) -> dict[str, int]:
    """幂等入库并提交。返回 inserted / updated / stale——stale 是库里有、这次目录里已经没有的项，
    只报数不删（删项得单独决定，免得模板库改版把在用的检测项弄丢）。"""
    if not rows:
        return {"inserted": 0, "updated": 0, "stale": 0}
    wanted = {(row["group_key"], row["item_key"]) for row in rows}
    existing_rows = await session.execute(select(BlindCheckItemCatalog.group_key, BlindCheckItemCatalog.item_key))
    existing = {(group_key, item_key) for group_key, item_key in existing_rows.all()}
    await session.execute(build_upsert_statement(rows, reset_implemented=reset_implemented))
    await session.commit()
    return {"inserted": len(wanted - existing), "updated": len(wanted & existing), "stale": len(existing - wanted)}
