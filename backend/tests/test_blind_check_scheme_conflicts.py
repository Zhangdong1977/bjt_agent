"""互相矛盾的检查项（任务 11）：互斥表、什么算「同时生效」、冲突清单指回提交的下标，
校验接口的 ``conflicts``，以及官方方案库全部方案过得了校验、按互斥表没有冲突。

前半部分直接构造规范化后的 ``CheckItem``（带机器值），不依赖任何文件；后半部分读真实的检测项目录与
官方方案库（本机没有目录时跳过）。
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from pydantic import ValidationError

from backend.schemas.blind_check_scheme import (
    MAX_CONFLICTS,
    CheckItem,
    CheckItemInput,
    SchemeConflict,
    SchemeValidateResponse,
)
from backend.services import blind_check_official_schemes as official
from backend.services import blind_check_scheme_conflicts as m
from backend.services.blind_check_catalog import DEFAULT_SCHEMA_PATH
from backend.services.blind_check_scheme_catalog import SchemeCatalog, build_catalog, load_catalog
from backend.services.blind_check_scheme_parse import validate_items

pytestmark = pytest.mark.unit

NO_PAGE_NUMBER = ("pagesetup", "no_page_number")
NO_HEADER_FOOTER = ("pagesetup", "no_header_footer")
NO_TOC = ("toc", "no_toc")
REQUIRE_TOC = ("toc", "require_toc")
NO_IMAGE = ("content", "no_image")


def _switch_keys() -> frozenset[tuple[str, str]]:
    """互斥表里按「开关」取值的项：把关项，以及页码阿拉伯数字 / 页码连续 / 图片彩色 / 图片徽标这类。"""
    keys = {rule.gate for rule in m.CONFLICT_RULES}
    keys.update(
        {
            ("pagesetup", "page_num_arabic"),
            ("pagesetup", "page_num_continuous"),
            ("figure", "check_image_color"),
            ("content", "check_image_logo"),
            ("heading", "must_bold"),
        }
    )
    return frozenset(keys)


# 为「是」才算提了要求；为「否」不会被检查
SWITCH_KEYS = _switch_keys()


def _check(key: tuple[str, str], raw, value, *, enabled: bool = True) -> CheckItem:
    group_key, item_key = key
    return CheckItem(
        group_key=group_key,
        item_key=item_key,
        label=f"{group_key}.{item_key}",
        raw=raw,
        value=value,
        display=str(value),
        enabled=enabled,
        source={"kind": "paste"},
    )


def _switch(key: tuple[str, str], raw: str = "是", *, enabled: bool = True) -> CheckItem:
    """一个开关项：默认「是」。"""
    value = None if raw is None else raw == "是"
    return _check(key, raw, value, enabled=enabled)


def _requirement(key: tuple[str, str], *, raw="任意", enabled: bool = True) -> CheckItem:
    """一项已填了要求的检查项：开关项为「是」，其余项带任意一个机器值。"""
    if key in SWITCH_KEYS:
        return _switch(key, "是", enabled=enabled) if raw == "任意" else _switch(key, raw, enabled=enabled)
    return _check(key, raw, raw if raw != "任意" else "任意值", enabled=enabled)


def _pairs(conflicts: list[SchemeConflict]) -> list[tuple[str, str]]:
    return [(conflict.key_a, conflict.key_b) for conflict in conflicts]


# ---------------------------------------------------------------------------
# 互斥表：任务说明点名的几类
# ---------------------------------------------------------------------------


def test_a_page_number_prohibition_conflicts_with_each_page_number_requirement():
    items = [_switch(NO_PAGE_NUMBER), *(_requirement(key) for key in m.PAGE_NUMBER_ITEMS)]

    conflicts = m.find_conflicts(items)

    assert _pairs(conflicts) == [("pagesetup.no_page_number", f"{group}.{key}") for group, key in m.PAGE_NUMBER_ITEMS]
    for position, conflict in enumerate(conflicts, start=1):
        assert (conflict.index_a, conflict.index_b, conflict.disable_index) == (0, position, position)
        assert conflict.disable_key == conflict.key_b
    message = conflicts[0].message
    # 名字取检测项的 label；没给中文名时退回「分组.检测项」
    assert message.startswith("「pagesetup.no_page_number」为「是」时文档里不应有页码，「pagesetup.page_num_align」却对页码提了要求")
    assert "建议停用「pagesetup.page_num_align」" in message and "改为「否」或停用它" in message


def test_names_in_the_message_come_from_the_item_label():
    gate = _switch(NO_PAGE_NUMBER).model_copy(update={"label": "不允许设置页码"})
    other = _requirement(("pagesetup", "page_num_align")).model_copy(update={"label": "页码对齐方式"})

    (conflict,) = m.find_conflicts([gate, other])

    assert conflict.message == (
        "「不允许设置页码」为「是」时文档里不应有页码，「页码对齐方式」却对页码提了要求，两项同时启用会互相矛盾。"
        "建议停用「页码对齐方式」；如果招标文件其实允许页码，请把「不允许设置页码」改为「否」或停用它。"
    )


@pytest.mark.parametrize(
    ("gate", "other"),
    [
        (_switch(NO_PAGE_NUMBER, enabled=False), _requirement(("pagesetup", "page_num_align"))),
        (_switch(NO_PAGE_NUMBER, "否"), _requirement(("pagesetup", "page_num_align"))),
        (_switch(NO_PAGE_NUMBER, None), _requirement(("pagesetup", "page_num_align"))),
        (_switch(NO_PAGE_NUMBER), _requirement(("pagesetup", "page_num_align"), enabled=False)),
        (_switch(NO_PAGE_NUMBER), _requirement(("pagesetup", "page_num_align"), raw=None)),
        (_switch(NO_PAGE_NUMBER), _requirement(("pagesetup", "page_num_arabic"), raw="否")),
    ],
    ids=["gate-disabled", "gate-no", "gate-empty", "other-disabled", "other-empty", "other-switch-no"],
)
def test_nothing_conflicts_unless_both_items_would_really_be_checked(gate, other):
    """口径与引擎一致：停用、要求为空、开关为「否」的项不会被检查，也就不与别的项矛盾。"""
    assert m.find_conflicts([gate, other]) == []


def test_two_prohibitions_that_official_texts_write_together_do_not_conflict():
    """「不得设置页眉、页脚和页码」会落成两条禁令：方向一致，不算矛盾。"""
    assert m.find_conflicts([_switch(NO_HEADER_FOOTER), _switch(NO_PAGE_NUMBER)]) == []


def test_header_footer_prohibition_covers_margins_and_page_numbers_with_distinct_explanations():
    items = [
        _switch(NO_HEADER_FOOTER),
        *(_requirement(key) for key in m.HEADER_FOOTER_MARGIN_ITEMS),
        _requirement(("pagesetup", "page_num_align")),
    ]

    conflicts = m.find_conflicts(items)

    assert _pairs(conflicts) == [
        ("pagesetup.no_header_footer", "pagesetup.header_margin_cm"),
        ("pagesetup.no_header_footer", "pagesetup.footer_margin_cm"),
        ("pagesetup.no_header_footer", "pagesetup.page_num_align"),
    ]
    assert all(conflict.disable_index == conflict.index_b for conflict in conflicts)
    assert "到页面边缘的距离" in conflicts[0].message
    # 页码那一对要说清「页脚只允许有页码」这种情况只能人工核对
    assert "包括页码" in conflicts[2].message and "只能人工核对" in conflicts[2].message


def test_toc_prohibition_conflicts_with_toc_format_items_and_with_requiring_a_toc():
    items = [_switch(NO_TOC), _requirement(REQUIRE_TOC), *(_requirement(key) for key in m.TOC_FORMAT_ITEMS)]

    conflicts = m.find_conflicts(items)

    assert _pairs(conflicts) == [
        ("toc.no_toc", "toc.require_toc"),
        *(("toc.no_toc", f"toc.{key}") for _, key in m.TOC_FORMAT_ITEMS),
    ]
    # 「不许有目录」对「必须有目录」：两项只能留一个，不替用户定停用哪一个
    choose_one, *formats = conflicts
    assert choose_one.disable_index is None and choose_one.disable_key is None
    assert "只能保留一项" in choose_one.message and "请按招标原文停用其中一项" in choose_one.message
    assert [conflict.disable_index for conflict in formats] == list(range(2, 2 + len(m.TOC_FORMAT_ITEMS)))
    # 「要求设置目录」为「否」时不是要求，不冲突
    assert m.find_conflicts([_switch(NO_TOC), _switch(REQUIRE_TOC, "否")]) == []


def test_image_prohibition_conflicts_with_items_that_ask_something_of_images():
    items = [_switch(NO_IMAGE), *(_requirement(key) for key in m.IMAGE_ITEMS)]

    conflicts = m.find_conflicts(items)

    assert _pairs(conflicts) == [("content.no_image", f"{group}.{key}") for group, key in m.IMAGE_ITEMS]
    assert all(conflict.disable_index == conflict.index_b for conflict in conflicts)
    assert m.find_conflicts([_switch(NO_IMAGE), _requirement(("figure", "check_image_color"), raw="否")]) == []


@pytest.mark.parametrize(
    ("gate", "other", "fragment"),
    [
        (("heading", "no_bold"), ("heading", "must_bold"), "只能保留一项"),
        (("pagesetup", "no_cover"), ("pagesetup", "cover_font"), "文档里不应有封面"),
        (("pagesetup", "no_cover"), ("pagesetup", "cover_no_page_number"), "文档里不应有封面"),
        (("figure", "no_shapes"), ("figure", "shape_line_exact_pt"), "文档里不应有图形"),
    ],
)
def test_the_same_pattern_covers_bold_covers_and_shapes(gate, other, fragment):
    """任务说明「至少覆盖」之外、同一类的三组：标题加粗二选一、不允许封面、不得插入图形。"""
    (conflict,) = m.find_conflicts([_switch(gate), _requirement(other)])

    assert (conflict.key_a, conflict.key_b) == (f"{gate[0]}.{gate[1]}", f"{other[0]}.{other[1]}")
    assert fragment in conflict.message


def test_the_same_pair_is_reported_once_pointing_at_the_first_two_rows():
    """提交里同一个检测项出现两次时（编辑器不让加，接口不拦），同一对矛盾只报一次，指回最先出现的两行。"""
    items = [_switch(NO_TOC, "否"), _switch(NO_PAGE_NUMBER), _switch(NO_PAGE_NUMBER), _requirement(("pagesetup", "page_num_align"))]

    conflicts = m.find_conflicts(items)

    assert [(conflict.index_a, conflict.index_b) for conflict in conflicts] == [(1, 3)]


def test_indexes_must_match_the_items():
    with pytest.raises(ValueError):
        m.find_conflicts([], indexes=[0])


# ---------------------------------------------------------------------------
# 接到校验结果上：下标对回提交列表；校验接口的响应
# ---------------------------------------------------------------------------


def _mini_catalog() -> SchemeCatalog:
    """只含互斥表涉及的两个检测项 + 一个取值写错的字号项的小目录（接口测试也用它）。"""
    return build_catalog(
        {
            "rules_version": 2,
            "rule_schema": {
                "pagesetup": {
                    "label": "页面设置",
                    "fields": [
                        {"key": "no_page_number", "label": "不允许设置页码", "type": "check", "level": "fatal", "default": True},
                        {
                            "key": "page_num_align", "label": "页码对齐方式", "type": "select", "level": "normal",
                            "options": [["left", "左对齐"], ["center", "居中"], ["right", "右对齐"]],
                        },
                    ],
                },
                "toc": {
                    "label": "目录",
                    "fields": [
                        {"key": "no_toc", "label": "不允许设置目录", "type": "check", "level": "fatal", "default": True},
                        {"key": "require_toc", "label": "要求设置目录", "type": "check", "level": "fatal", "default": True},
                    ],
                },
            },
        }
    )


def _inputs(*rows: tuple[tuple[str, str], str | None]) -> list[CheckItemInput]:
    return [
        CheckItemInput(group_key=group, item_key=key, raw=raw, source={"kind": "paste"}) for (group, key), raw in rows
    ]


def _validation(items: list[CheckItemInput]) -> tuple[list[CheckItem], list, list[SchemeConflict]]:
    valid, errors = validate_items(items, catalog=_mini_catalog())
    return valid, errors, m.conflicts_after_validation(valid, errors, total=len(items))


def test_conflicts_point_back_to_the_submitted_list_skipping_items_that_failed():
    items = _inputs(
        (("pagesetup", "page_num_align"), "斜着"),  # 0：取值无法识别，不在规范化结果里
        (("pagesetup", "no_page_number"), "是"),  # 1
        (("toc", "require_toc"), "是"),  # 2
        (("toc", "no_toc"), "是"),  # 3
        (("pagesetup", "page_num_align"), "居中"),  # 4
    )

    valid, errors, conflicts = _validation(items)

    assert [error.index for error in errors] == [0] and len(valid) == 4
    # 下标是提交列表里的位置，不是规范化结果里的位置
    assert [(conflict.key_a, conflict.key_b, conflict.index_a, conflict.index_b) for conflict in conflicts] == [
        ("pagesetup.no_page_number", "pagesetup.page_num_align", 1, 4),
        ("toc.no_toc", "toc.require_toc", 3, 2),
    ]
    assert [conflict.disable_index for conflict in conflicts] == [4, None]


def test_a_mismatch_between_the_validation_and_the_submitted_list_reports_nothing_and_logs(caplog):
    """冲突只是提示：对不上就不报，不能让校验出错。"""
    with caplog.at_level(logging.WARNING, logger=m.logger.name):
        assert m.conflicts_after_validation([], [], total=2) == []

    assert "对不上" in caplog.text


def test_validate_response_carries_conflicts_and_defaults_to_an_empty_list():
    assert SchemeValidateResponse(items=[], errors=[]).conflicts == []
    conflict = SchemeConflict(index_a=1, index_b=2, key_a="toc.no_toc", key_b="toc.require_toc", message="互相矛盾")
    assert conflict.disable_index is None and conflict.disable_key is None
    with pytest.raises(ValidationError):
        SchemeConflict(**{**conflict.model_dump(), "index_b": -1})
    with pytest.raises(ValidationError):
        SchemeValidateResponse(items=[], errors=[], conflicts=[conflict] * (MAX_CONFLICTS + 1))


class _User:
    id = "user-1"
    username = "张三"
    external_user_id = 42
    enterprise_name = "某公司"
    interior_user = False


def test_validate_route_returns_conflicts_next_to_items_and_errors(monkeypatch):
    """接口把冲突放进响应：不影响 items / errors，下标指回入参；没有矛盾时是空列表。"""
    from backend.api import blind_check_scheme as route

    monkeypatch.setattr(route, "load_catalog", _mini_catalog)
    items = _inputs(
        (("pagesetup", "no_page_number"), "是"),
        (("toc", "require_toc"), "是"),
        (("toc", "no_toc"), "是"),
    ) + [CheckItemInput(group_key="toc", item_key="no_such_item", raw="是", source={"kind": "paste"})]

    response = asyncio.run(route.validate_scheme(route.SchemeValidateRequest(items=items), _User()))

    assert isinstance(response, SchemeValidateResponse)
    assert [(error.index, error.message) for error in response.errors] == [(3, "检测项目录里没有「toc.no_such_item」")]
    assert [(conflict.key_a, conflict.key_b, conflict.index_a, conflict.index_b) for conflict in response.conflicts] == [
        ("toc.no_toc", "toc.require_toc", 2, 1)
    ]
    assert response.conflicts[0].message.startswith("「不允许设置目录」与「要求设置目录」同时启用")

    quiet = asyncio.run(route.validate_scheme(route.SchemeValidateRequest(items=items[:1]), _User()))
    assert quiet.conflicts == [] and len(quiet.items) == 1


# ---------------------------------------------------------------------------
# 互斥表与真实检测项目录、官方方案库（本机没有目录时跳过）
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def real_catalog() -> SchemeCatalog:
    if not DEFAULT_SCHEMA_PATH.is_file():
        pytest.skip("本机没有检测项目录")
    return load_catalog()


def test_every_key_in_the_table_exists_and_each_gate_is_a_switch(real_catalog):
    for rule in m.CONFLICT_RULES:
        gate = real_catalog.get(*rule.gate)
        assert gate is not None and gate.field_type == "check", rule.code
        assert rule.others and rule.gate not in rule.others, rule.code
        assert "{a}" in rule.why and "{b}" in rule.why, rule.code
        for key in rule.others:
            assert real_catalog.get(*key) is not None, (rule.code, key)


def test_rule_codes_are_unique_and_the_response_bound_covers_the_table():
    codes = [rule.code for rule in m.CONFLICT_RULES]
    assert len(codes) == len(set(codes))
    # 同一对检测项每条规则最多报一次：冲突条数不会超过表里成对的总数
    assert sum(len(rule.others) for rule in m.CONFLICT_RULES) <= MAX_CONFLICTS


def test_the_table_follows_the_catalog_where_it_lists_a_whole_family(real_catalog):
    """页码类、目录格式类、封面格式类是「整族」列进去的：目录里新增这类检测项时这里会红，提醒补进互斥表。"""
    in_group = lambda group: {key for key_group, key in real_catalog.by_key if key_group == group}  # noqa: E731

    assert {key for key in in_group("pagesetup") if key.startswith("page_num_")} == {key for _, key in m.PAGE_NUMBER_ITEMS}
    assert in_group("toc") - {"no_toc", "require_toc"} == {key for _, key in m.TOC_FORMAT_ITEMS}
    # 「封面必须为空白页」说的是平台模板自带的封面页留空，不算对封面的格式要求
    assert {key for key in in_group("pagesetup") if key.startswith("cover_")} - {"cover_blank"} == {
        key for _, key in m.COVER_ITEMS
    }


@pytest.fixture(scope="module")
def real_library():
    if not (official.LIBRARY_DIR / "rules_md").is_dir():
        pytest.skip("本机没有官方方案库目录")
    return official.load_library()


def test_every_official_scheme_validates_without_errors(real_library):
    """官方方案库全部方案的可导入检查项，逐条过得了编辑校验的规范化（2026-12-23 按用户提供的暗标编制规范重做后：24 条方案、794 条检查项；此前 2026-12-17 是 39 条方案、907 条检查项）。"""
    assert len(real_library.schemes) >= 24
    total = 0
    for scheme in real_library.schemes:
        valid, errors = validate_items([item.to_input() for item in scheme.items])
        assert errors == [], (scheme.id, [(error.index, error.message) for error in errors])
        # 编辑校验重新规范化出来的机器值，与装载时的逐项一致
        assert [item.value for item in valid] == [item.check.value for item in scheme.items], scheme.id
        total += len(valid)
    assert total >= 794


def test_no_official_scheme_has_conflicting_items(real_library):
    """按互斥表，官方方案库里没有任何一条方案同时启用互相矛盾的检查项。有就说明互斥表或装载口径有问题。"""
    offenders: dict[str, list[tuple[str, str]]] = {}
    for scheme in real_library.schemes:
        valid, errors = validate_items([item.to_input() for item in scheme.items])
        conflicts = m.conflicts_after_validation(valid, errors, total=scheme.import_count)
        if conflicts:
            offenders[scheme.id] = [(conflict.key_a, conflict.key_b) for conflict in conflicts]

    assert not offenders, offenders
