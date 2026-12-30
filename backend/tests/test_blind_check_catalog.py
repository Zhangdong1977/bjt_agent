"""暗标检测项目录（任务 02）：从模板库 schema 构建目录行、名称索引、幂等入库。

纯单测：不连数据库 / Redis，不请求 conftest 的任何 fixture。目录行直接从仓库里的检测项目录
定义文件（docs/blind_check_rules/catalog/platform_rule_schema.json）构建；入库只编译 SQL 语句、
用假 session 走一遍薄封装，不真的执行。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from sqlalchemy.dialects import postgresql

from backend.models import BlindCheckItemCatalog
from backend.services.blind_check_catalog import (
    GROUP_LABELS,
    HEURISTIC_ITEM_KEYS,
    IMAGE_ITEM_KEYS,
    LAYOUT_ITEM_KEYS,
    SEMANTIC_ITEM_KEYS,
    SUPPORT_MODES,
    build_catalog_rows,
    build_label_index,
    build_upsert_statement,
    classify_support_mode,
    load_schema,
    resolve_item,
    schema_specs,
    spec_from_row,
    upsert_catalog_rows,
)
from backend.services.blind_check_rules_md import RuleTable, parse_rules_markdown
from backend.services.blind_check_values import FieldSpec

EXPECTED_GROUP_COUNTS = {
    "pagesetup": 34,
    "toc": 13,
    "heading": 73,
    "body": 27,
    "paragraph": 9,
    "figure": 44,
    "content": 10,
    "other": 4,
}
# 列：Base 注入的 id / 双审计列，加本项维护的 implemented（导入不写它）
_ROW_EXCLUDED_COLUMNS = {"id", "created_at", "updated_at", "implemented"}
_MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "055_blind_check_item_catalog.sql"


@pytest.fixture(scope="module")
def schema() -> dict:
    return load_schema()


@pytest.fixture(scope="module")
def rows(schema: dict) -> list[dict]:
    return build_catalog_rows(schema)


def _by_key(rows: list[dict]) -> dict[tuple[str, str], dict]:
    return {(row["group_key"], row["item_key"]): row for row in rows}


# ---------------------------------------------------------------------------
# 目录行：规模、唯一性、列
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_catalog_has_214_items_in_8_groups(rows: list[dict]):
    counts = {group_key: sum(1 for row in rows if row["group_key"] == group_key) for group_key in EXPECTED_GROUP_COUNTS}
    assert len(rows) == 214
    assert counts == EXPECTED_GROUP_COUNTS


@pytest.mark.unit
def test_group_key_item_key_is_unique(rows: list[dict]):
    identities = [(row["group_key"], row["item_key"]) for row in rows]
    assert len(set(identities)) == len(identities)


@pytest.mark.unit
def test_rows_carry_exactly_the_catalog_columns_and_never_implemented(rows: list[dict]):
    columns = {column.name for column in BlindCheckItemCatalog.__table__.columns} - _ROW_EXCLUDED_COLUMNS
    assert all(set(row) == columns for row in rows)


@pytest.mark.unit
@pytest.mark.parametrize("column", ["group_key", "item_key", "label", "field_type", "default_level", "support_mode"])
def test_rows_never_leave_required_columns_empty(rows: list[dict], column: str):
    assert all(row[column] for row in rows)


@pytest.mark.unit
def test_default_value_is_json_text_that_round_trips(schema: dict, rows: list[dict]):
    defaults = {
        (group_key, field["key"]): field.get("default")
        for group_key, section in schema["rule_schema"].items()
        for field in section["fields"]
    }
    for row in rows:
        expected = defaults[(row["group_key"], row["item_key"])]
        assert (row["default_value"] is None) if expected is None else (json.loads(row["default_value"]) == expected)
    # 抽查三种形态：字符串带引号、布尔、列表；模板库给 null 的为 NULL
    by_key = _by_key(rows)
    assert by_key[("pagesetup", "paper")]["default_value"] == '"A4"'
    assert by_key[("heading", "no_bold")]["default_value"] == "true"
    assert by_key[("body", "font_names")]["default_value"] == '["宋体"]'
    assert by_key[("heading", "lv1_must_bold")]["default_value"] is None


@pytest.mark.unit
def test_rows_carry_the_template_definitions(rows: list[dict], schema: dict):
    by_key = _by_key(rows)
    paper = by_key[("pagesetup", "paper")]
    assert paper["label"] == "纸张大小"
    assert paper["field_type"] == "select"
    assert paper["unit"] is None
    assert paper["default_level"] == "fatal"
    assert paper["options"] == [["A4", "A4（21×29.7cm）"], ["A3", "A3"], ["A5", "A5"], ["Letter", "Letter"]]
    assert paper["aliases"] == ["纸张大小", "页面大小"]
    # 没有对应列的定义信息进 extra：判定说明、空值口径、分组中文名、模板库版本
    assert paper["extra"]["group_label"] == "页面设置"
    assert paper["extra"]["rules_version"] == schema["rules_version"]
    assert paper["extra"]["schema_fetched_at"] == schema["fetched_at"]
    assert "help" not in paper["extra"]  # 模板库这一项本来就没写说明

    caption_font = by_key[("figure", "caption_font_names")]
    assert caption_font["extra"]["empty_value"] == "inherit"
    assert caption_font["extra"]["empty_label"] == "同正文"
    assert "默认「同正文」" in caption_font["extra"]["help"]

    indent = by_key[("body", "first_line_indent_chars")]
    assert indent["extra"]["unit_options"] == [["字符", "字符"], ["磅", "磅"], ["厘米", "厘米"]]
    assert indent["extra"]["unit_key"] == "first_line_indent_unit"


@pytest.mark.unit
def test_group_labels_match_the_template_groups(schema: dict):
    assert GROUP_LABELS == schema["groups"] == schema["dimensions"]


@pytest.mark.unit
def test_number_style_options_carry_the_corrected_arabic_label(schema: dict):
    """目录副本与旧数据的唯一差别：「全阿拉伯多级」的第三个示例是 1.1.1（旧数据误作 1.1.3，
    照抄标签的 15 行「要求」因此对不上选项——见 docs/blind_check_rules/catalog/README.md）。"""
    field = next(field for field in schema["rule_schema"]["heading"]["fields"] if field["key"] == "number_style")
    assert dict(field["options"])["arabic"] == "全阿拉伯多级：一级“1.” 二级“1.1” 三级“1.1.1、”……以“、”或空格结尾"
    assert not any("1.1.3" in label for _, label in field["options"])


# ---------------------------------------------------------------------------
# 支持方式
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_every_support_mode_is_valid(rows: list[dict]):
    assert {row["support_mode"] for row in rows} == set(SUPPORT_MODES)


@pytest.mark.unit
def test_support_mode_counts(rows: list[dict]):
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["support_mode"]] = counts.get(row["support_mode"], 0) + 1
    # 「额外敏感关键词」按文字匹配就能判（任务 19），2026-12-18 起归确定性：确定性 190、语义 2
    assert counts == {"deterministic": 190, "heuristic": 13, "layout": 7, "image": 2, "semantic": 2}


@pytest.mark.unit
def test_every_key_named_in_the_layer_sets_exists_in_the_catalog(rows: list[dict]):
    """分层集合里写错 key（2026-12-17 验收时就写过一个不存在的 chars_per_page）会悄悄落进
    「读 docx 即可判定」——这里直接拦住。"""
    keys = {row["item_key"] for row in rows}
    for name, layer_set in (
        ("LAYOUT_ITEM_KEYS", LAYOUT_ITEM_KEYS),
        ("IMAGE_ITEM_KEYS", IMAGE_ITEM_KEYS),
        ("SEMANTIC_ITEM_KEYS", SEMANTIC_ITEM_KEYS),
        ("HEURISTIC_ITEM_KEYS", HEURISTIC_ITEM_KEYS),
    ):
        unknown = sorted(layer_set - keys)
        assert not unknown, f"{name} 里有目录中不存在的 key：{unknown}"


@pytest.mark.unit
def test_items_named_in_each_layer_are_classified_into_it(rows: list[dict]):
    modes = {(row["group_key"], row["item_key"]): row["support_mode"] for row in rows}
    keys = {item_key for _, item_key in modes}
    for item_key in LAYOUT_ITEM_KEYS & keys:
        assert classify_support_mode(item_key) == "layout"
    for item_key in IMAGE_ITEM_KEYS & keys:
        assert classify_support_mode(item_key) == "image"
    for item_key in SEMANTIC_ITEM_KEYS & keys:
        assert classify_support_mode(item_key) == "semantic"
    for item_key in HEURISTIC_ITEM_KEYS & keys:
        assert classify_support_mode(item_key) == "heuristic"
    assert modes[("other", "max_pages")] == "layout"
    # 每行字符数要看排版结果，不是读 docx 能判的
    assert modes[("pagesetup", "chars_per_line")] == "layout"
    assert modes[("content", "check_image_logo")] == "image"
    assert modes[("content", "no_bidder_name")] == "semantic"
    assert modes[("pagesetup", "cover_font")] == "heuristic"
    assert modes[("body", "font_names")] == "deterministic"
    assert classify_support_mode("something_new") == "deterministic"


# ---------------------------------------------------------------------------
# 模板库写坏了不带病导入
# ---------------------------------------------------------------------------


def _schema(*fields: dict) -> dict:
    return {"rule_schema": {"body": {"label": "正文", "fields": list(fields)}}}


def _field(**changes: object) -> dict:
    field = {"key": "font_names", "label": "正文字体", "type": "font", "level": "fatal", "default": ["宋体"], "alias": ["正文字体"]}
    field.update(changes)
    return field


@pytest.mark.unit
@pytest.mark.parametrize(
    ("field", "reason"),
    [
        (_field(key=""), "缺 key"),
        (_field(label=None), "缺 key"),
        (_field(type="colour"), "未知的字段类型"),
        (_field(level="danger"), "未知的等级"),
        (_field(options=[["宋体"]]), "options"),
        (_field(alias="正文字体"), "alias"),
    ],
)
def test_broken_field_is_rejected(field: dict, reason: str):
    with pytest.raises(ValueError, match=reason):
        build_catalog_rows(_schema(field))


@pytest.mark.unit
def test_duplicate_key_in_one_group_is_rejected():
    with pytest.raises(ValueError, match="重复"):
        build_catalog_rows(_schema(_field(), _field(label="另一个")))


@pytest.mark.unit
def test_same_key_in_different_groups_is_fine():
    group = {"label": "正文", "fields": [_field()]}
    rows = build_catalog_rows({"rule_schema": {"body": group, "heading": group}})
    assert [(row["group_key"], row["item_key"]) for row in rows] == [("body", "font_names"), ("heading", "font_names")]


@pytest.mark.unit
def test_load_schema_rejects_a_file_without_rule_schema(tmp_path: Path):
    path = tmp_path / "schema.json"
    path.write_text(json.dumps({"groups": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="rule_schema"):
        load_schema(path)


# ---------------------------------------------------------------------------
# 名称索引：把「分组 + 检测项」对到目录项
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_label_index_resolves_labels_aliases_and_group_keys(schema: dict):
    index = build_label_index(schema)
    assert resolve_item(index, "页面设置", "纸张大小") == ("pagesetup", "paper")
    assert resolve_item(index, "页面设置", "页面大小") == ("pagesetup", "paper")  # 别名
    assert resolve_item(index, "pagesetup", "纸张大小") == ("pagesetup", "paper")  # 分组给 key 也行
    # 不计空白、不分大小写、全角半角不分
    assert resolve_item(index, " 页面 设置 ", " 纸张大小 ") == ("pagesetup", "paper")
    assert resolve_item(index, "正文", "times new roman") == ("body", "west_font_names")
    assert resolve_item(index, "正文", "ＴＩＭＥＳ ＮＥＷ ＲＯＭＡＮ") == ("body", "west_font_names")


@pytest.mark.unit
def test_same_label_in_two_groups_resolves_to_two_items(schema: dict):
    index = build_label_index(schema)
    assert resolve_item(index, "标题", "标题字体") == ("heading", "font_names")
    assert resolve_item(index, "图表", "标题字体") == ("figure", "caption_font_names")


@pytest.mark.unit
def test_unknown_or_misgrouped_label_resolves_to_none(schema: dict):
    index = build_label_index(schema)
    assert resolve_item(index, "正文", "纸张大小") is None  # 名字对、分组错：不跨组猜
    assert resolve_item(index, "页面设置", "没有这一项") is None
    assert resolve_item(index, "不存在的分组", "纸张大小") is None


@pytest.mark.unit
def test_every_item_is_reachable_by_its_own_label(schema: dict):
    index = build_label_index(schema)
    for group_key, section in schema["rule_schema"].items():
        for field in section["fields"]:
            assert resolve_item(index, section["label"], field["label"]) == (group_key, field["key"])


@pytest.mark.unit
def test_own_label_wins_over_another_items_alias(schema: dict):
    index = build_label_index(schema)
    # 「标题字符间距」是「禁止自定义字符间距/缩放」的别名，但它首先是「标题字符间距」自己的中文名
    assert resolve_item(index, "标题", "标题字符间距") == ("heading", "char_spacing")
    assert resolve_item(index, "标题", "禁止自定义字符间距/缩放") == ("heading", "no_custom_char_spacing")
    assert resolve_item(index, "正文", "正文字符间距") == ("body", "char_spacing")
    assert resolve_item(index, "正文", "特殊标点") == ("body", "special_puncts")


@pytest.mark.unit
def test_alias_shared_by_two_items_of_one_group_is_not_resolved(schema: dict):
    index = build_label_index(schema)
    assert resolve_item(index, "段落", "段落前后不") is None  # 「段落前后不得有间距」「段落前后不得有空行」共用
    assert resolve_item(index, "图表", "图表内字体") is None  # 「图表字体」「图表内字体额外设置」共用
    assert resolve_item(index, "标题", "标题重新开始编号") is None  # 「标题编号连续性」「各部分独立编号」共用
    assert resolve_item(index, "段落", "段落前后不得有空行") == ("paragraph", "no_empty_lines")


@pytest.mark.unit
def test_an_alias_never_leads_to_an_unrelated_item(schema: dict):
    index = build_label_index(schema)
    own_labels = {(section["label"], field["label"]): (group_key, field["key"]) for group_key, section in schema["rule_schema"].items() for field in section["fields"]}
    unresolved: set[tuple[str, str]] = set()
    for group_key, section in schema["rule_schema"].items():
        for field in section["fields"]:
            for alias in field.get("alias") or []:
                resolved = resolve_item(index, section["label"], alias)
                # 别名要么对回自己，要么对回同名的中文名，要么因共用而认不出
                assert resolved in (None, (group_key, field["key"]), own_labels.get((section["label"], alias)))
                if resolved is None:
                    unresolved.add((section["label"], alias))
    assert unresolved == {("段落", "段落前后不"), ("图表", "图表内字体"), ("标题", "标题重新开始编号")}


# ---------------------------------------------------------------------------
# 取值定义：schema 字段与目录行两条来路给出同一份定义
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_schema_specs_cover_every_item_and_rows_round_trip_to_the_same_spec(schema: dict, rows: list[dict]):
    specs = schema_specs(schema)
    assert len(specs) == len(rows)
    for row in rows:
        assert spec_from_row(row) == specs[(row["group_key"], row["item_key"])]
    assert specs[("pagesetup", "paper")].options == (("A4", "A4（21×29.7cm）"), ("A3", "A3"), ("A5", "A5"), ("Letter", "Letter"))
    assert specs[("figure", "caption_font_names")].empty_value == "inherit"
    assert specs[("other", "max_pages")].unit == "页"
    assert isinstance(specs[("body", "font_names")], FieldSpec)


# ---------------------------------------------------------------------------
# 入库：幂等 upsert，不动 implemented
# ---------------------------------------------------------------------------


def _rows() -> list[dict]:
    row = {"label": "正文字体", "field_type": "font", "unit": None, "default_level": "fatal", "default_value": '["宋体"]', "options": [["宋体", "宋体"]], "aliases": ["正文字体"], "support_mode": "deterministic", "extra": {"group_label": "正文"}}
    return [{**row, "group_key": "pagesetup", "item_key": "paper"}, {**row, "group_key": "body", "item_key": "font_names"}]


def _sql(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


def _set_clause(statement) -> str:
    return _sql(statement).split("DO UPDATE SET")[1]


@pytest.mark.unit
def test_upsert_statement_refreshes_definitions_on_conflict_and_leaves_implemented_alone():
    statement = build_upsert_statement(_rows())
    sql = _sql(statement)
    assert "ON CONFLICT (group_key, item_key) DO UPDATE SET" in sql
    set_clause = sql.split("DO UPDATE SET")[1]
    for column in ("label", "field_type", "unit", "default_level", "default_value", "options", "aliases", "support_mode", "extra"):
        assert f"{column} = excluded.{column}" in set_clause
    assert "updated_at = now()" in set_clause  # Core 层 upsert 不经过 ORM，得自己写
    assert "implemented" not in set_clause  # 已有的行不动它
    assert "created_at" not in set_clause
    insert_clause = sql.split("DO UPDATE SET")[0]
    assert "implemented" in insert_clause  # 新插入的行显式写未实现
    assert [value for key, value in statement.compile(dialect=postgresql.dialect()).params.items() if key.startswith("implemented")] == [False, False]


@pytest.mark.unit
def test_upsert_statement_resets_implemented_only_when_asked():
    compiled = build_upsert_statement(_rows(), reset_implemented=True).compile(dialect=postgresql.dialect())
    reset_param = re.search(r"implemented = %\((\w+)\)s", str(compiled).split("DO UPDATE SET")[1])
    assert reset_param is not None
    assert compiled.params[reset_param.group(1)] is False


class _FakeResult:
    def __init__(self, rows: list[tuple[str, str]]):
        self._rows = rows

    def all(self) -> list[tuple[str, str]]:
        return self._rows


class _FakeSession:
    """只认两种语句：SELECT 回既有的 (group_key, item_key)，其余记下来不执行。"""

    def __init__(self, existing: list[tuple[str, str]] | None = None):
        self._existing = existing or []
        self.executed: list = []
        self.commits = 0

    async def execute(self, statement):
        if statement.is_select:
            return _FakeResult(self._existing)
        self.executed.append(statement)

    async def commit(self) -> None:
        self.commits += 1


@pytest.mark.asyncio
@pytest.mark.unit
async def test_upsert_counts_inserted_updated_and_stale_and_commits_once():
    session = _FakeSession(existing=[("body", "font_names"), ("other", "gone")])
    stats = await upsert_catalog_rows(session, _rows())
    assert stats == {"inserted": 1, "updated": 1, "stale": 1}
    assert len(session.executed) == 1
    assert session.commits == 1
    assert "implemented" not in _set_clause(session.executed[0])


@pytest.mark.asyncio
@pytest.mark.unit
async def test_upsert_can_reset_implemented():
    session = _FakeSession()
    await upsert_catalog_rows(session, _rows(), reset_implemented=True)
    assert "implemented = " in _set_clause(session.executed[0])


@pytest.mark.asyncio
@pytest.mark.unit
async def test_upsert_with_no_rows_touches_nothing():
    session = _FakeSession()
    assert await upsert_catalog_rows(session, []) == {"inserted": 0, "updated": 0, "stale": 0}
    assert session.executed == []
    assert session.commits == 0


# ---------------------------------------------------------------------------
# 迁移 055 与模型对得上
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_migration_055_creates_every_model_column_with_audit_columns_and_indexes():
    sql = _MIGRATION.read_text(encoding="utf-8")
    create_block = sql.split("CREATE TABLE IF NOT EXISTS blind_check_item_catalog (", 1)[1].split(");", 1)[0]
    column_lines = [line.strip() for line in create_block.splitlines() if line.strip()]
    assert {line.split()[0] for line in column_lines} == {column.name for column in BlindCheckItemCatalog.__table__.columns}
    assert sum("TIMESTAMPTZ NOT NULL DEFAULT now()" in line for line in column_lines) == 2  # created_at / updated_at
    assert "implemented BOOLEAN NOT NULL DEFAULT FALSE" in create_block
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_blind_check_item_catalog_group_item" in sql
    assert "ON blind_check_item_catalog(group_key, item_key)" in sql
    assert "CREATE INDEX IF NOT EXISTS ix_blind_check_item_catalog_group_key" in sql


@pytest.mark.unit
def test_model_declares_the_same_unique_and_index_names_as_the_migration():
    table = BlindCheckItemCatalog.__table__
    uniques = [constraint.name for constraint in table.constraints if constraint.name and constraint.name.startswith("uq_")]
    assert uniques == ["uq_blind_check_item_catalog_group_item"]
    assert [index.name for index in table.indexes] == ["ix_blind_check_item_catalog_group_key"]


# ---------------------------------------------------------------------------
# 检查项表解析（官方方案库 rules_md，格式见 sales/scripts/blind-rules/COLLECT_GUIDE.md §6）
# ---------------------------------------------------------------------------

_SAMPLE = """# 河南

## 08-1 河南省 关于在全省工程建设项目招标投标领域实行“暗标”评审工作的通知

- 核对：来源类别：省级专门文件｜发布机关：河南省发展和改革委员会｜文号：豫发改公管〔2026〕663号｜采集状态：已提取｜原文出处：https://fgw.henan.gov.cn/x.html
- 附件：无（正文内嵌在网页里）
**录入说明**：本通知只定了政策与匿名要求。

| 分组 | 检测项 | 要求 | 等级 |
|---|---|---|---|
| 内容检查 | 不允许出现投标人名称 | 是 | 废标项 |
|  正文  |  正文字体  |  宋体  |  未明确  |
| 其他检查 | 页数上限 |  | 未明确 |
| 图表 | 附表/附图标题字体（同正文） | （空） | 废标项 |
| 目录 | 少一列 | 废标项 |

**招标原文**

> 【二、（二）规范投标文件编制】“暗标”部分不得显示投标人名称
- 核对：这一行在招标原文之后，不该被当成元数据

**附：取到但未单列方案的相关文件**

- 2026-11-27 某某通知（文本副本 `sources/text/河南/08_extra2.txt`）

## 08-2 第二条（没有表）

- 核对：来源类别：省级配套文件｜采集状态：仅政策要求
**录入说明**：只有说明。
"""


@pytest.mark.unit
def test_rules_markdown_parser_reads_tables_and_ignores_source_text():
    first, second = parse_rules_markdown(_SAMPLE, province="河南")
    assert (first.province, first.title) == ("河南", "08-1 河南省 关于在全省工程建设项目招标投标领域实行“暗标”评审工作的通知")
    assert first.meta.startswith("- 核对：来源类别：省级专门文件")  # 「- 附件：」行与招标原文之后的「- 核对」都不顶掉它
    assert first.note.startswith("**录入说明**：本通知只定了政策")
    assert [(item.group, item.label, item.value, item.level) for item in first.items] == [
        ("内容检查", "不允许出现投标人名称", "是", "废标项"),
        ("正文", "正文字体", "宋体", "未明确"),  # 单元格两头的空白去掉
        ("其他检查", "页数上限", "", "未明确"),  # 「要求」允许为空
        ("图表", "附表/附图标题字体（同正文）", "（空）", "废标项"),
    ]
    assert first.unparsed == ("| 目录 | 少一列 | 废标项 |",)  # 表写坏了的行单独记下，不悄悄丢
    assert (second.scheme_id, second.title, second.items, second.note) == ("08-2", "08-2 第二条（没有表）", (), "**录入说明**：只有说明。")


@pytest.mark.unit
def test_rules_markdown_parser_reads_three_column_tables_by_the_header():
    """现行写法是三列表（不写等级）：行按表头定列数——三列表里多写一格「废标项」的行是写坏了，不悄悄按四列解析。"""
    three_column = (
        "# 贵州\n\n## 06-1 贵州省 某通知\n\n**录入说明**：检查项不分等级。\n\n"
        "| 分组 | 检测项 | 要求 |\n|---|---|---|\n"
        "| 内容检查 | 不允许出现投标人名称 | 是 |\n"
        "|  正文  |  正文字体  |  宋体  |\n"
        "| 其他检查 | 页数上限 |  |\n"
        "| 正文 | 正文字号 | 小四 | 废标项 |\n\n**招标原文**\n\n> 【一】原文。\n"
    )
    table, = parse_rules_markdown(three_column, province="贵州")
    assert table.scheme_id == "06-1" and table.note == "**录入说明**：检查项不分等级。"
    assert [(item.group, item.label, item.value, item.level) for item in table.items] == [
        ("内容检查", "不允许出现投标人名称", "是", ""),  # 三列表的行没有等级：空串
        ("正文", "正文字体", "宋体", ""),  # 单元格两头的空白去掉
        ("其他检查", "页数上限", "", ""),  # 「要求」允许为空
    ]
    assert table.unparsed == ("| 正文 | 正文字号 | 小四 | 废标项 |",)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("title", "scheme_id"),
    [
        ("08-1 河南省 关于……的通知", "08-1"),
        ("08-1  标题前隔了两个空格", "08-1"),
        ("109 信阳市公共资源交易中心", ""),  # 没有方案编号的旧写法：不硬认
        ("08-1", ""),  # 只有编号、没有标题
        ("2026-1 通知", ""),
        ("08-1号文", ""),
    ],
)
def test_scheme_id_is_the_numbering_prefix_of_the_heading(title: str, scheme_id: str):
    assert RuleTable("河南", title).scheme_id == scheme_id
