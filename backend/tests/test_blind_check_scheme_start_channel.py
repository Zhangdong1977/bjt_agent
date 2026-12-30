"""发起接口的任务来源 ``channel``（任务 23：插件页面新流程）。

``POST /blind-check/scheme/tasks`` 原来固定落 ``channel=web``；现在接受可选的 ``channel``
（``web`` / ``plugin``，缺省 ``web``），写进任务行。旧流程的 ``plugin_legacy`` 只能由旧创建接口产生，
从这里传入要 422。执行侧按 ``channel`` 分流（``plugin`` 与 ``web`` 都走服务端检查引擎）由
``test_blind_check_scheme_start.py`` 的 ``test_scheme_tasks_run_the_engine_with_the_callers_session`` 覆盖，
这里只核发起接口。

夹具与假件沿用 ``test_blind_check_scheme_start``（内存里的检测项目录、发起接口的假会话）。
"""

from __future__ import annotations

import pytest

from backend.models.blind_check_task import CHANNEL_PLUGIN, CHANNEL_PLUGIN_LEGACY, CHANNEL_WEB
from backend.tests.test_blind_check_scheme_start import (  # noqa: F401  (pytest 靠导入把夹具带进本模块)
    _StartDb,
    _document,
    _payload,
    _start,
    _tasks,
    _client,
    catalog,
    lifecycle,
)

pytestmark = pytest.mark.unit

FORBIDDEN_CHANNELS = [
    CHANNEL_PLUGIN_LEGACY,
    "Web",
    "WEB",
    " plugin",
    "",
    "mobile",
]


def test_channel_defaults_to_web_when_omitted(tmp_path, catalog, lifecycle):
    db = _StartDb(document=_document(tmp_path))

    response = _start(_client(db), _payload())

    assert response.status_code == 201, response.text
    assert response.json()["channel"] == CHANNEL_WEB
    assert _tasks(db)[0].channel == CHANNEL_WEB


def test_plugin_channel_is_stored_on_the_task_row(tmp_path, catalog, lifecycle):
    db = _StartDb(document=_document(tmp_path))

    response = _start(_client(db), _payload(channel=CHANNEL_PLUGIN))

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["channel"] == CHANNEL_PLUGIN
    task = _tasks(db)[0]
    # 插件新流程：来源是 plugin，但没有工具会话（文档是导出上传的副本，不是本机只读工具查的）
    assert task.channel == CHANNEL_PLUGIN and task.tool_session_id is None
    assert body["tool_session_id"] is None
    # 其余与 web 任务相同：文档已上传，初始状态 created；照常写派发行
    assert task.status == "created" and task.document_id == _payload()["document_id"]
    assert task.celery_task_id and lifecycle.dispatch, "插件任务与 web 任务走同一条派发通道"


def test_explicit_web_channel_is_the_same_as_the_default(tmp_path, catalog, lifecycle):
    db = _StartDb(document=_document(tmp_path))

    response = _start(_client(db), _payload(channel="web"))

    assert response.status_code == 201, response.text
    assert _tasks(db)[0].channel == CHANNEL_WEB


@pytest.mark.parametrize("channel", FORBIDDEN_CHANNELS, ids=repr)
def test_legacy_and_unknown_channels_are_rejected_before_any_write(tmp_path, catalog, lifecycle, channel):
    db = _StartDb(document=_document(tmp_path))

    response = _start(_client(db), _payload(channel=channel))

    # 请求体校验拦下：422、不落任务、不写派发、不做预检
    assert response.status_code == 422, response.text
    assert "channel" in response.text
    assert _tasks(db) == [] and db.added == [] and db.commits == 0
    assert lifecycle.authorize == [] and lifecycle.authorize_free == [] and lifecycle.dispatch == []


def test_null_channel_is_rejected(tmp_path, catalog, lifecycle):
    db = _StartDb(document=_document(tmp_path))

    response = _start(_client(db), _payload(channel=None))

    assert response.status_code == 422, response.text
    assert _tasks(db) == []


def test_channel_field_is_not_part_of_the_scheme_snapshot(tmp_path, catalog, lifecycle):
    db = _StartDb(document=_document(tmp_path))

    _start(_client(db), _payload(channel=CHANNEL_PLUGIN))

    # 来源是任务行的属性，方案快照里不存：同一套方案从两端发起，快照应当一样
    assert "channel" not in _tasks(db)[0].scheme_snapshot
