"""任务 01：暗标任务表解耦（来源 / 方案 / 待检文档 / 批注列，工具会话可空）。

对应迁移 054。这里只做不连库的单元校验：模型映射、响应结构与迁移 DDL 三者一致；
旧流程的行为由既有暗标单测覆盖（test_blind_check_protocol / cancel_reason / timeouts）。
"""

from pathlib import Path

import pytest

from backend.models import BlindCheckTask
from backend.models.blind_check_task import (
    BLIND_CHECK_CHANNELS,
    CHANNEL_PLUGIN,
    CHANNEL_PLUGIN_LEGACY,
    CHANNEL_WEB,
)
from backend.schemas.blind_check import BlindCheckTaskResponse

MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "054_blind_check_scheme_columns.sql"
# 迁移 054 新增的列（模型里的名字）
NEW_COLUMNS = (
    "channel",
    "scheme_id",
    "scheme_name",
    "scheme_snapshot",
    "document_id",
    "annotated_file_path",
    "annotated_generated_at",
)


def _migration_sql() -> str:
    return MIGRATION.read_text(encoding="utf-8")


@pytest.mark.unit
def test_tool_session_is_nullable_and_new_flow_needs_no_session():
    """方案化流程不建工具会话：tool_session_id 映射可空，模型对象不传也能构造。"""
    column = BlindCheckTask.__table__.c.tool_session_id
    assert column.nullable is True
    task = BlindCheckTask(user_id="u1", requirement_text="行距固定值25磅", channel=CHANNEL_WEB)
    assert task.tool_session_id is None
    assert task.channel == CHANNEL_WEB


@pytest.mark.unit
def test_channel_defaults_to_legacy_plugin_flow():
    """不显式给来源时落为旧流程——存量行与旧创建接口的行为由此保证。

    Python 侧的 default 在 flush 时才生效（构造出的对象上属性还是 None，同表 status 列一样），
    所以这里直接校验列定义，而不是校验刚构造的对象。
    """
    column = BlindCheckTask.__table__.c.channel
    assert column.nullable is False
    python_default = column.default.arg
    if callable(python_default):
        python_default = python_default(None)
    assert python_default == CHANNEL_PLUGIN_LEGACY
    # SQLAlchemy 2.0 对字符串形式的 server_default 存的是 str，旧版本是 TextClause——两种都取得到值
    assert getattr(column.server_default.arg, "text", column.server_default.arg) == CHANNEL_PLUGIN_LEGACY


@pytest.mark.unit
def test_channel_constants_are_distinct():
    assert BLIND_CHECK_CHANNELS == {CHANNEL_PLUGIN_LEGACY, CHANNEL_PLUGIN, CHANNEL_WEB}
    assert len(BLIND_CHECK_CHANNELS) == 3


@pytest.mark.unit
@pytest.mark.parametrize("column", NEW_COLUMNS)
def test_every_new_model_column_has_a_migration_line(column: str):
    """新代码引用的每一列都必须有对应迁移（023/040/041/043/044 同族教训）。"""
    assert f"ALTER TABLE blind_check_tasks ADD COLUMN IF NOT EXISTS {column} " in _migration_sql()
    assert BlindCheckTask.__table__.c[column] is not None


@pytest.mark.unit
def test_migration_backfills_legacy_channel_and_relaxes_session():
    sql = _migration_sql()
    # 回填在固化非空之前
    backfill = sql.index("UPDATE blind_check_tasks SET channel = 'plugin_legacy' WHERE channel IS NULL")
    set_not_null = sql.index("ALTER TABLE blind_check_tasks ALTER COLUMN channel SET NOT NULL")
    assert backfill < set_not_null
    assert "ALTER TABLE blind_check_tasks ALTER COLUMN channel SET DEFAULT 'plugin_legacy'" in sql
    assert "ALTER TABLE blind_check_tasks ALTER COLUMN tool_session_id DROP NOT NULL" in sql
    assert "CREATE INDEX IF NOT EXISTS ix_blind_check_tasks_document_id" in sql


@pytest.mark.unit
def test_response_schema_accepts_scheme_flow_task_and_legacy_payload():
    base = {
        "id": "t1",
        "tool_session_id": None,
        "requirement_text": "x",
        "document_name": "a.docx",
        "document_revision": None,
        "snapshot_id": None,
        "scope": None,
        "status": "created",
        "celery_task_id": None,
        "summary": None,
        "error_message": None,
        "started_at": None,
        "completed_at": None,
        "created_at": "2026-12-17T00:00:00+08:00",
    }
    scheme_flow = BlindCheckTaskResponse.model_validate(
        {**base, "channel": CHANNEL_WEB, "scheme_name": "信阳市公共资源交易中心", "document_id": "d1"}
    )
    assert scheme_flow.tool_session_id is None
    assert scheme_flow.channel == CHANNEL_WEB
    assert scheme_flow.scheme_name == "信阳市公共资源交易中心"
    assert scheme_flow.document_id == "d1"
    assert scheme_flow.annotated_generated_at is None

    # 旧接口的载荷没有这些字段：仍按旧流程解析
    legacy = BlindCheckTaskResponse.model_validate({**base, "tool_session_id": "s1"})
    assert legacy.tool_session_id == "s1"
    assert legacy.channel == CHANNEL_PLUGIN_LEGACY
    assert legacy.scheme_id is None
