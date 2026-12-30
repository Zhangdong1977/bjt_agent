"""检测项目录的只读视图（services/blind_check_scheme_catalog，任务 05）。

纯单测：不连数据库 / Redis、不调模型。目录从手拼的 schema 构建（见 blind_check_scheme_fixtures），
另有一个用例读仓库里的检测项目录定义文件（docs/blind_check_rules/catalog/，随仓库走）核对总量。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.schemas.blind_check_scheme import SchemeCatalogResponse
from backend.services import blind_check_scheme_catalog as module
from backend.services.blind_check_catalog import SUPPORT_MODES
from backend.services.blind_check_values import FATAL, INFO, NORMAL
from backend.tests import blind_check_scheme_fixtures as fx

pytestmark = pytest.mark.unit


def _names(catalog, group_key: str) -> list[str]:
    return [entry.item_key for entry in catalog.entries if entry.group_key == group_key]


def test_catalog_keeps_active_fields_and_drops_legacy_or_hidden_ones():
    catalog = fx.synthetic_catalog()

    assert [key for key, _ in catalog.groups] == ["pagesetup", "toc", "heading", "body", "paragraph", "figure", "content", "other"]
    assert dict(catalog.groups)["other"] == "其他检查"
    # 旧口径（legacy）、隐藏（hidden）、名字带「（旧」的都不在
    assert _names(catalog, "pagesetup") == ["paper", "margin_top_cm", "margin_bottom_cm", "no_cover", "cover_blank"]
    assert len(catalog.entries) == len(catalog.by_key) == 20


def test_entry_carries_identity_value_definition_and_support_mode():
    catalog = fx.synthetic_catalog()
    entry = catalog.get("body", "size_half_points")

    assert entry.name == "正文 · 正文字号"
    assert entry.aliases == ("正文字号",)
    assert entry.field_type == "select" and entry.unit is None
    assert entry.options[0] == (28, "四号（14磅）")
    assert entry.default_level == FATAL
    assert entry.support_mode in SUPPORT_MODES and entry.support_mode == "deterministic"
    assert entry.spec.item_key == "size_half_points" and entry.spec.options[0] == (28, "四号（14磅）")
    # 「页数上限」要看排版结果，判成 layout——这就是界面上「能否自动检查」的依据
    assert catalog.get("other", "max_pages").support_mode == "layout"


@pytest.mark.parametrize(
    ("level", "expected"),
    [("fatal", FATAL), ("normal", NORMAL), ("info", INFO), ("off", NORMAL), (None, NORMAL), ("什么", NORMAL)],
)
def test_default_level_maps_off_and_unknown_to_normal(level, expected):
    schema = fx.synthetic_schema()
    schema["rule_schema"]["other"]["fields"][1]["level"] = level
    assert module._default_level(level) == expected
    assert module.build_catalog(schema).get("other", "no_comments").default_level == expected


def test_get_tolerates_case_and_full_width():
    catalog = fx.synthetic_catalog()
    assert catalog.get("BODY", "FONT_NAMES").item_key == "font_names"
    assert catalog.get("ｂｏｄｙ", "font_names").item_key == "font_names"
    assert catalog.get(" body ", " font_names ").item_key == "font_names"
    assert catalog.get("body", "nope") is None
    assert catalog.default_level("body", "font_names") == FATAL
    assert catalog.default_level("nope", "nope") == NORMAL


def test_resolve_accepts_label_alias_key_and_group_shorthand():
    catalog = fx.synthetic_catalog()

    assert catalog.resolve("正文", "正文字体").key == ("body", "font_names")
    assert catalog.resolve("正文", "正文所用文字").key == ("body", "font_names")  # 别名
    assert catalog.resolve("body", "font_names").key == ("body", "font_names")  # key
    assert catalog.resolve("段落", "行间距").key == ("paragraph", "line_spacing")
    assert catalog.resolve("其他", "页数上限").key == ("other", "max_pages")  # 分组简写
    assert catalog.resolve("其他", "不得超过固定页数").key == ("other", "max_pages")


def test_resolve_stays_inside_the_group_and_rejects_unknown_names():
    catalog = fx.synthetic_catalog()

    # 「字体」在正文组与图表组是两个检测项：跨组不给猜
    assert catalog.resolve("正文", "表内字体") is None
    assert catalog.resolve("图表", "表内字体").key == ("figure", "font_names")
    assert catalog.resolve("正文", "字号") is None  # 不是「正文字号」的别名
    assert catalog.resolve("", "正文字体") is None
    assert catalog.resolve("正文", "") is None
    # 旧口径项的别名跟着它一起不认了
    assert catalog.resolve("页面设置", "单位对齐方式") is None
    assert catalog.resolve("页面设置", "检查西文字体") is None
    assert catalog.resolve("页面设置", "旧口径项") is None


def test_resolve_ignores_trailing_bracket_note_when_unique_in_group():
    catalog = fx.synthetic_catalog()

    assert catalog.resolve("目录", "附表/附图标题对齐方式").key == ("toc", "caption_align")
    assert catalog.resolve("目录", "表题对齐方式").key == ("toc", "caption_align")
    # 去掉括注后指向多个检测项的不收：认不出好过认错
    schema = fx.synthetic_schema()
    schema["rule_schema"]["toc"]["fields"].append(
        {"key": "caption_align_2", "label": "附表/附图标题对齐方式（表题用）", "type": "select", "level": "info"}
    )
    two = module.build_catalog(schema)
    assert two.resolve("目录", "附表/附图标题对齐方式") is None
    assert two.resolve("目录", "附表/附图标题对齐方式（同正文）").key == ("toc", "caption_align")
    assert two.resolve("目录", "附表/附图标题对齐方式（表题用）").key == ("toc", "caption_align_2")


def test_catalog_response_groups_entries_in_catalog_order():
    response = module.catalog_response(fx.synthetic_catalog())

    assert isinstance(response, SchemeCatalogResponse)
    assert [(group.key, group.label, len(group.items)) for group in response.groups] == [
        ("pagesetup", "页面设置", 5), ("toc", "目录", 2), ("heading", "标题", 3), ("body", "正文", 2),
        ("paragraph", "段落", 1), ("figure", "图表", 3), ("content", "内容检查", 2), ("other", "其他检查", 2),
    ]
    paper = response.groups[0].items[0]
    assert (paper.group_key, paper.item_key, paper.label, paper.default_level, paper.support_mode) == (
        "pagesetup", "paper", "纸张大小", "fatal", "deterministic"
    )
    assert [(option.value, option.label) for option in paper.options] == [("A4", "A4（21×29.7cm）"), ("A3", "A3")]
    assert response.groups[0].items[1].unit == "厘米" and response.groups[0].items[1].options is None
    # 往返 JSON 不变（接口响应模型序列化得了）
    assert SchemeCatalogResponse.model_validate(json.loads(response.model_dump_json())) == response


def test_load_catalog_caches_by_file_signature(tmp_path: Path, monkeypatch):
    path = tmp_path / "schema.json"
    path.write_text(json.dumps(fx.synthetic_schema(), ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(module, "_cache", {})

    first = module.load_catalog(path)
    assert module.load_catalog(path) is first  # 文件没变：同一份
    path.write_text(json.dumps(fx.synthetic_schema(), ensure_ascii=False) + "\n", encoding="utf-8")
    second = module.load_catalog(path)
    assert second is not first and second.entries == first.entries


def test_real_template_schema_builds_a_complete_catalog():
    """读仓库里的检测项目录定义文件：214 个字段里，去掉 6 个旧口径 / 隐藏的，剩 208 个。"""
    # 定义文件随仓库走（任务 34 起在官方方案库的 catalog/ 下）：读不到就是真缺文件，不跳过
    catalog = module.load_catalog()
    assert len(catalog.entries) == 208
    assert [key for key, _ in catalog.groups] == ["pagesetup", "toc", "heading", "body", "paragraph", "figure", "content", "other"]
    assert not {"check_west_font", "figure_unit_align_mode", "require_outline_level", "legacy_skip_font_size"} & {
        entry.item_key for entry in catalog.entries
    }
    assert catalog.resolve("图表", "附表/附图标题对齐方式").key == ("figure", "caption_align")
    assert catalog.resolve("其他", "页数上限").key == ("other", "max_pages")
    assert {entry.default_level for entry in catalog.entries} == {FATAL, NORMAL, INFO}
