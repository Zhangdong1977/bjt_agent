"""检查项与方案快照的数据约定（schemas/blind_check_scheme.py）。"""

import pytest
from pydantic import ValidationError

from backend.schemas.blind_check_scheme import (
    MAX_ITEMS,
    CheckItem,
    CheckItemInput,
    SchemeSnapshot,
    SchemeStartRequest,
)

pytestmark = pytest.mark.unit


def _item(**overrides) -> dict:
    item = {
        "group_key": "body",
        "item_key": "font_names",
        "raw": "宋体",
        "source": {"kind": "official", "scheme_id": "07-1", "quote": "正文采用宋体", "where": "第 4 页（三）"},
    }
    item.update(overrides)
    return item


def test_item_defaults():
    item = CheckItemInput(group_key="body", item_key="font_names", source={"kind": "paste"})
    assert item.enabled is True and item.raw is None


def test_source_kind_vocabulary_is_closed():
    with pytest.raises(ValidationError):
        CheckItemInput(**_item(source={"kind": "platform_template"}))


def test_input_drops_level_fields():
    """检查项不分等级：客户端就算带了等级，入参模型也不收；完整形态的等级只由服务端记（一律废标项）。"""
    item = CheckItemInput.model_validate(_item(level="critical", level_source="guess"))
    assert "level" not in item.model_dump() and "level_source" not in item.model_dump()
    full = CheckItem(label="正文字体", group_label="正文", value=["宋体"], display="宋体", **item.model_dump())
    assert (full.level, full.level_source) == ("fatal", "scheme")
    assert "level_basis" not in full.model_dump()["source"]


def test_full_item_keeps_machine_value_untyped():
    item = CheckItem(**_item(), value={"rule": "exact", "pt": 25}, display="固定值25磅", inherit_from=["heading", "font_names"])
    assert item.value == {"rule": "exact", "pt": 25}
    assert item.inherit_from == ["heading", "font_names"]


def test_input_drops_machine_value_fields():
    """客户端就算带了 value / display，入参模型也不收——机器值只能由服务端算。"""
    item = CheckItemInput.model_validate(_item(value="伪造", display="伪造"))
    assert not hasattr(item, "value") and not hasattr(item, "display")
    assert "value" not in item.model_dump()


def test_keys_and_raw_are_bounded():
    with pytest.raises(ValidationError):
        CheckItemInput(**_item(group_key=""))
    with pytest.raises(ValidationError):
        CheckItemInput(**_item(raw="字" * 1_001))
    assert len(CheckItemInput(**_item(raw="字" * 1_000)).raw) == 1_000


def test_start_request_requires_at_least_one_item_and_bounds_the_rest():
    base = {"document_id": "0195a5b6-5f0a-7e6e-9c4a-2f1f6f0f8a11", "name": "示例方案", "source_kind": "paste"}
    with pytest.raises(ValidationError):
        SchemeStartRequest(**base, items=[])
    with pytest.raises(ValidationError):
        SchemeStartRequest(**base, items=[_item()] * (MAX_ITEMS + 1))
    with pytest.raises(ValidationError):
        SchemeStartRequest(**{**base, "name": ""})
    request = SchemeStartRequest(**base, requirement_text="x" * 50_000, items=[_item()])
    assert len(request.items) == 1 and request.official_scheme_id is None


def test_snapshot_round_trips_through_json():
    full = CheckItem(**_item(), label="正文字体", group_label="正文", value=["宋体"], display="宋体")
    snapshot = SchemeSnapshot(name="示例", source_kind="paste", requirement_text="正文宋体", items=[full])
    restored = SchemeSnapshot.model_validate(snapshot.model_dump())
    assert restored == snapshot and restored.items[0].value == ["宋体"]
