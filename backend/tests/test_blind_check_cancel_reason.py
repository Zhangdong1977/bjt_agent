"""暗标「用户取消」误记与误扣费（2026-11-28 批次一 1.1）。

背景（32 号复盘 §四）：用户点取消、关闭 Word 任务窗格、插件因快照失效/文档切换判
工具失败，三条链路此前共用同一个取消标志，一律落库「用户取消了暗标检查」并扣费；
窗口内 45 个「用户取消」没有一个是用户点的。

本文件覆盖四件事：
  1. 取消原因的匹配与优先级（services/blind_check_cancel）；
  2. 三个入口各写各的原因：用户取消 / 页面关闭 / 文档状态变化；
  3. 中止信号 cancel 与 stop 的区分，Celery 侧不再覆盖接口已写的原因；
  4. 非用户原因不扣费：settle_task_consumption 的减免。

纯单测：假 DB（_FakeDb/_DbFactory）、SimpleNamespace 任务、monkeypatch 掉 Redis 与
broker；不请求 conftest 的任何 fixture，不连数据库 / Redis。
"""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from backend.agent.blind_check_agent import BlindCheckDocumentStateChanged
from backend.api import vsto_tools as vsto_tools_module
from backend.api.vsto_tools import close_session
from backend.services import billing as billing_module
from backend.services import blind_check_cancel as cancel_module
from backend.services import vsto_tool_broker as broker_module
from backend.services.blind_check_cancel import (
    DOCUMENT_SWITCHED,
    SESSION_CLOSED,
    SNAPSHOT_STALE,
    USER,
    DOCUMENT_SWITCHED_MESSAGE,
    SESSION_CLOSED_MESSAGE,
    SNAPSHOT_STALE_MESSAGE,
    USER_CANCELLED_MESSAGE,
    apply_cancel_reason,
    cancel_reason_for_tool_error,
    waived_cancel_reason,
)
from backend.tasks import blind_check_tasks as tasks_module
from backend.tasks.blind_check_tasks import (
    SIGNAL_CANCEL,
    SIGNAL_STOP,
    _settle_cancelled_task,
    is_blind_check_cancelled,
    set_blind_check_cancelled,
    stop_blind_check,
)
from backend.utils.time_utils import utc_now


# ---------------------------------------------------------------------------
# 假 DB / 假 Redis：与 test_blind_check_protocol.py 同一套手法
# ---------------------------------------------------------------------------


class _ScalarResult:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value

    def scalar_one(self):
        return self.value

    def scalars(self):
        # 被测代码用 .scalars().all() 取列表；返回带 all() 的容器。
        return _Rows(self.value) if isinstance(self.value, list) else self.value


class _Rows(list):
    def all(self):
        return list(self)


# 语句文本里出现的表名 → 假 DB 里给这类查询预备的结果队列。
# 按表路由而不是按调用顺序：被测函数的查询次序一变，顺序模式就会悄悄错位。
_TABLE_KEYWORDS = (
    "task_dispatch_outbox",
    "consumption_records",
    "blind_check_tasks",
    "vsto_tool_calls",
    "vsto_tool_sessions",
    "users",
)


class _FakeDb:
    """按语句引用的表返回预设结果的假会话；记录 add / commit。

    ``_FakeDb({"blind_check_tasks": [task, task], "vsto_tool_calls": [[call]]})``：
    同一张表每查一次弹出一个，用尽后重复最后一个。
    """

    def __init__(self, by_table=None, results=()):
        self.by_table = {key: list(value) for key, value in (by_table or {}).items()}
        self.results = list(results)
        self.added = []
        self.commits = 0

    async def execute(self, statement):
        text = str(statement).lower()
        for table in _TABLE_KEYWORDS:
            if table in text and table in self.by_table:
                queue = self.by_table[table]
                value = queue.pop(0) if len(queue) > 1 else queue[0]
                return _ScalarResult(value)
        if self.results:
            return _ScalarResult(self.results.pop(0))
        raise AssertionError(f"_FakeDb 没有为这条查询准备结果: {text[:160]}")

    def add(self, value):
        self.added.append(value)

    async def commit(self):
        self.commits += 1

    async def flush(self):
        pass

    async def refresh(self, _value):
        pass


class _DbFactory:
    def __init__(self, db):
        self.db = db

    def __call__(self):
        factory = self

        class _Context:
            async def __aenter__(self):
                return factory.db

            async def __aexit__(self, *_args):
                return False

        return _Context()


class _FakeRedis:
    """dict 假 Redis：只实现 set/get/delete/close，并记录 set 的键值。"""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.closed = 0

    def set(self, key, value, ex=None):
        self.store[key] = value
        return True

    def get(self, key):
        return self.store.get(key)

    def delete(self, key):
        self.store.pop(key, None)

    def close(self):
        self.closed += 1


class _DeadRedis(_FakeRedis):
    def set(self, key, value, ex=None):
        raise ConnectionError("redis down")

    def get(self, key):
        raise ConnectionError("redis down")


@pytest.fixture
def fake_redis(monkeypatch):
    client = _FakeRedis()
    monkeypatch.setattr(tasks_module, "_redis", lambda: client)
    tasks_module._stop_local.clear()
    yield client
    tasks_module._stop_local.clear()


def _task(**overrides):
    values = {
        "id": "task-1",
        "user_id": "user-1",
        "tool_session_id": "session-1",
        "status": "running",
        "snapshot_id": "snapshot-1",
        # _run_blind_check 构造 agent 时会读这几项
        "requirement_text": "正文宋体四号",
        "scope": None,
        "error_message": None,
        "cancel_reason": None,
        "completed_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _session(**overrides):
    values = {
        "id": "session-1",
        "user_id": "user-1",
        "status": "active",
        "expires_at": utc_now() + timedelta(minutes=10),
        "snapshot_id": "snapshot-1",
        "last_seen_at": utc_now(),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _call(**overrides):
    values = {
        "call_id": "call-1",
        "session_id": "session-1",
        "task_id": "task-1",
        "tool_name": "word_check_text_style",
        "status": "pending",
        "result": None,
        "error_message": None,
        "arguments": {"snapshot_id": "snapshot-1"},
        "answered_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _legacy_task_row(**overrides):
    """迁移 052 之前的旧行：对象上根本没有 cancel_reason 这个属性。"""
    values = {
        "id": "task-legacy",
        "status": "cancelled",
        "error_message": "用户取消了暗标检查",
        "completed_at": utc_now(),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


# ---------------------------------------------------------------------------
# 1. 文案匹配：插件回传的工具失败 → 取消原因
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_snapshot_stale_plugin_text_maps_to_snapshot_stale():
    # 插件 MyTaskPane.cs ExecuteBlindTool 的原文
    assert cancel_reason_for_tool_error("Word 文档已修改，当前检查快照失效，请重新检查") == SNAPSHOT_STALE
    # 旧插件不改文案；broker 对「成功结果但 snapshot_id 变了」的降级文案语义相同
    assert cancel_reason_for_tool_error("Word 文档快照已变化，本次工具结果已作废，请重新检查") == SNAPSHOT_STALE


@pytest.mark.unit
def test_document_switched_plugin_text_maps_to_document_switched():
    assert cancel_reason_for_tool_error("Word 文档已切换，请重新建立暗标检查任务") == DOCUMENT_SWITCHED


@pytest.mark.unit
def test_matching_is_substring_based_so_wrapped_text_still_matches():
    """分块工具/缓存会给原文案加前缀，按包含匹配才不漏。"""
    wrapped = "（本次检查已用相同参数调用过该工具，未再次执行）Word 文档已修改，当前检查快照失效，请重新检查"
    assert cancel_reason_for_tool_error(wrapped) == SNAPSHOT_STALE


@pytest.mark.unit
def test_other_failures_are_not_cancel_reasons():
    """超时、熔断、会话失效、未知工具都不是取消：仍按原路径处理。"""
    for error in (
        "VSTO 工具调用超时，文档可能已关闭或页面未连接",
        "VSTO 工具长时间没有新的进展，已停止等待（文档过大或插件无响应）",
        "Word 工具累计无应答时间已超过上限，本次检查不再发起新的文档扫描；请确认插件是否仍在响应，或缩小文档后重新检查",
        "VSTO session has expired; reopen the Word panel",
        "证据采集时间预算已用尽，跳过该项检查",
        # 同文件里属于「标书生成写入定位」链路的两句话，暗标链路收不到，也不能误命中
        "Word 文档已切换，请重新打开页面",
        "Word 文档已修改，请重新定位插入点后重试",
        "",
        None,
    ):
        assert cancel_reason_for_tool_error(error) is None, error


@pytest.mark.unit
def test_each_cancel_reason_has_its_own_user_facing_message():
    assert USER_CANCELLED_MESSAGE == "用户取消了暗标检查"
    assert SESSION_CLOSED_MESSAGE == "Word 页面已关闭，检查已取消"
    assert "文档内容已变化" in SNAPSHOT_STALE_MESSAGE and "请重新发起检查" in SNAPSHOT_STALE_MESSAGE
    assert "Word 文档已切换" in DOCUMENT_SWITCHED_MESSAGE and "重新建立暗标检查任务" in DOCUMENT_SWITCHED_MESSAGE
    # 四个原因的文案互不相同——这正是此前丢失的信息
    assert len({USER_CANCELLED_MESSAGE, SESSION_CLOSED_MESSAGE, SNAPSHOT_STALE_MESSAGE, DOCUMENT_SWITCHED_MESSAGE}) == 4


# ---------------------------------------------------------------------------
# 2. 优先级：原因只向更具体的方向改，用户取消不被改写
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_session_closed_does_not_downgrade_a_more_specific_reason():
    """快照失效后前端会自动关旧会话；迟到的 close_session 不能改掉 snapshot_stale。"""
    task = _task(status="cancelled", cancel_reason=SNAPSHOT_STALE, error_message=SNAPSHOT_STALE_MESSAGE)
    apply_cancel_reason(task, SESSION_CLOSED)
    assert task.cancel_reason == SNAPSHOT_STALE
    assert task.error_message == SNAPSHOT_STALE_MESSAGE


@pytest.mark.unit
def test_snapshot_stale_upgrades_session_closed_whichever_side_wrote_first():
    """竞态的另一半：close_session 先到、worker 后到，最终仍须是 snapshot_stale。"""
    task = _task(status="cancelled", cancel_reason=SESSION_CLOSED, error_message=SESSION_CLOSED_MESSAGE)
    apply_cancel_reason(task, SNAPSHOT_STALE)
    assert task.status == "cancelled"
    assert task.cancel_reason == SNAPSHOT_STALE
    assert task.error_message == SNAPSHOT_STALE_MESSAGE


@pytest.mark.unit
def test_finished_tasks_are_never_rewritten():
    for status in ("completed", "failed"):
        task = _task(status=status)
        apply_cancel_reason(task, SESSION_CLOSED)
        assert task.status == status
        assert task.cancel_reason is None


@pytest.mark.unit
def test_user_cancel_is_sticky_against_late_system_reasons():
    """用户确实点了取消：照常计费；迟到的文档状态失败不能把它改成减免。"""
    task = _task(status="cancelled", cancel_reason=USER, error_message=USER_CANCELLED_MESSAGE)
    apply_cancel_reason(task, SNAPSHOT_STALE)
    assert task.cancel_reason == USER
    assert task.error_message == USER_CANCELLED_MESSAGE


# ---------------------------------------------------------------------------
# 3a. 入口一：用户点取消 → user
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.unit
async def test_user_cancel_endpoint_writes_user_reason(monkeypatch):
    from backend.api.blind_check import cancel_task

    task = _task(status="running", celery_task_id="celery-1")
    pending = _call()
    db = _FakeDb({"blind_check_tasks": [task], "vsto_tool_calls": [[pending]]})
    monkeypatch.setattr(
        "backend.services.task_lifecycle.cancel_pending_dispatch",
        _async_value(False),
    )
    monkeypatch.setattr(
        "backend.services.task_lifecycle.finalize_task_usage", _async_value(True), raising=False
    )
    monkeypatch.setattr(
        "backend.services.task_lifecycle.enqueue_billing_settlement",
        lambda *_args, **_kwargs: None,
    )
    sentinel = object()
    stop_calls = []
    monkeypatch.setattr(tasks_module, "set_blind_check_cancelled", lambda task_id: stop_calls.append(task_id))
    monkeypatch.setattr(tasks_module, "_publish", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("backend.celery_app.celery_app.control.revoke", lambda *_a, **_k: None)
    monkeypatch.setattr(vsto_tools_module, "publish_tool_result", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(vsto_tools_module, "discard_tool_result", lambda *_args, **_kwargs: None)

    await cancel_task("task-1", db, SimpleNamespace(id="user-1"))

    assert task.status == "cancelled"
    assert task.cancel_reason == USER
    assert task.error_message == USER_CANCELLED_MESSAGE
    # 用户取消仍走「用户取消」信号（Celery 侧据此写同一句文案）
    assert stop_calls == ["task-1"]


# ---------------------------------------------------------------------------
# 3b. 入口二：页面关闭 → session_closed，且不再改任务状态
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.unit
async def test_close_session_writes_session_closed_and_sends_stop_not_cancel(monkeypatch, fake_redis):
    task = _task(status="running")
    pending = _call()
    # close_session 依次查：会话、pending 调用、活跃任务
    db = _FakeDb({"vsto_tool_sessions": [_session()], "vsto_tool_calls": [[pending]], "blind_check_tasks": [[task]]})
    published = []
    monkeypatch.setattr(vsto_tools_module, "publish_tool_result", lambda call_id, result: published.append(result))
    monkeypatch.setattr(vsto_tools_module, "discard_tool_result", lambda *_args, **_kwargs: None)

    await close_session("session-1", db, SimpleNamespace(id="user-1"))

    assert task.status == "cancelled"
    assert task.cancel_reason == SESSION_CLOSED
    assert task.error_message == SESSION_CLOSED_MESSAGE
    # 关键区别：发的是 stop，不是 cancel
    assert fake_redis.store == {f"{tasks_module._CANCEL_PREFIX}task-1": SIGNAL_STOP}
    assert pending.status == "failed" and pending.error_message == "Word 工具会话已关闭"


@pytest.mark.asyncio
@pytest.mark.unit
async def test_close_session_does_not_overwrite_snapshot_stale(monkeypatch, fake_redis):
    """竞态：worker 已先一步落了 snapshot_stale，页面关闭随后到达。"""
    task = _task(status="cancelled", cancel_reason=SNAPSHOT_STALE, error_message=SNAPSHOT_STALE_MESSAGE)
    db = _FakeDb({"vsto_tool_sessions": [_session()], "vsto_tool_calls": [[]], "blind_check_tasks": [[task]]})
    monkeypatch.setattr(vsto_tools_module, "publish_tool_result", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(vsto_tools_module, "discard_tool_result", lambda *_args, **_kwargs: None)

    await close_session("session-1", db, SimpleNamespace(id="user-1"))

    assert task.cancel_reason == SNAPSHOT_STALE
    assert task.error_message == SNAPSHOT_STALE_MESSAGE


# ---------------------------------------------------------------------------
# 3c. 入口三：插件回传文档状态失败 → agent 当场中止
#
# 改前（探针实证）：工具返回这两句失败后 agent 当普通失败——继续发后续工具调用、
# 继续调 LLM 研判，最后以 completed 收场，随后被页面关闭改记成「用户取消」并扣费。
# 改后：工具一返回就抛 BlindCheckDocumentStateChanged，不再发任何调用。
# ---------------------------------------------------------------------------


def _tool_result(success: bool, content: str = "", error: str | None = None):
    from mini_agent.tools.base import ToolResult

    return ToolResult(success=success, content=content, error=error)


class _RecordingBroker:
    """不出网、不连库：在指定工具上返回插件原文的失败，其余返回成功。"""

    def __init__(self, fail_on: str | None, error: str | None = None):
        self.fail_on = fail_on
        self.error = error
        self.calls: list[str] = []

    async def request(self, tool_name, arguments, **_options):
        self.calls.append(tool_name)
        if tool_name == self.fail_on:
            return {"success": False, "data": {}, "content": "", "error": self.error}
        if tool_name == "word_get_overview":
            data = {"snapshot_id": "snap-1", "paragraph_count": 100, "document_revision": "a|b|100|100|hash"}
        else:
            data = {"coverage": "complete", "checked_count": 10, "violation_count": 0, "violations": []}
        return {"success": True, "data": data, "content": json.dumps(data), "error": None}


class _RecordingLLM:
    """每次 generate 计数并返回一个固定的最终 JSON（不带工具调用）。"""

    def __init__(self):
        self.calls = 0
        self.received_tools: list | None = None

    async def generate(self, messages=None, tools=None):
        self.calls += 1
        self.received_tools = tools
        return SimpleNamespace(
            content=json.dumps(
                {
                    "summary": {"overall": "fail"},
                    "findings": [
                        {
                            "verdict": "violation",
                            "severity": "critical",
                            "title": "页边距与要求不符",
                            "description": "上边距实测 3cm，要求 2.5cm",
                            "rule_references": ["page.margin"],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            thinking=None,
            tool_calls=None,
            finish_reason="stop",
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=10, total_tokens=20),
        )


_REQUIREMENT = "正文宋体四号，行距固定值 28 磅，页边距上下 2.5 厘米，页眉页脚含页码，不得出现公司名称"


def _build_agent(monkeypatch, tmp_path, *, fail_on: str | None, error: str | None = None):
    """真正走 BlindCheckAgent.__init__，只把 LLM 客户端与 broker 打桩。"""
    import backend.services.usage_recorder as usage_recorder
    from backend.agent import blind_check_agent as agent_module
    from backend.config import get_settings

    broker = _RecordingBroker(fail_on, error)
    llm = _RecordingLLM()
    monkeypatch.setattr(agent_module, "VstoToolBroker", lambda **_kwargs: broker)
    monkeypatch.setattr(agent_module, "create_llm_client", lambda **_kwargs: llm)
    monkeypatch.setattr(usage_recorder, "instrument_llm_client", lambda client: client)
    # 工作区目录重定向到临时目录，不在仓库 workspace/ 下留 UUID 目录
    # workspace_path 是只读 property；改它底层的 workspace_dir 字段（绝对路径原样返回）
    monkeypatch.setattr(get_settings(), "workspace_dir", tmp_path)
    agent = agent_module.BlindCheckAgent(
        task_id="task-1",
        tool_session_id="session-1",
        requirement_text=_REQUIREMENT,
        session_factory=None,
    )
    return agent, broker, llm


_SNAPSHOT_STALE_PLUGIN_TEXT = "Word 文档已修改，当前检查快照失效，请重新检查"
_DOCUMENT_SWITCHED_PLUGIN_TEXT = "Word 文档已切换，请重新建立暗标检查任务"


@pytest.mark.asyncio
@pytest.mark.unit
async def test_agent_aborts_immediately_on_snapshot_stale(monkeypatch, tmp_path):
    agent, broker, llm = _build_agent(
        monkeypatch, tmp_path, fail_on="word_check_text_style", error=_SNAPSHOT_STALE_PLUGIN_TEXT
    )

    with pytest.raises(BlindCheckDocumentStateChanged) as exc_info:
        await agent.run_blind_check()

    assert exc_info.value.cancel_reason == SNAPSHOT_STALE
    assert exc_info.value.tool_name == "word_check_text_style"
    # 改前：失败后还会再发 1 个工具调用 + 1 次 LLM；改后：当场停手
    assert broker.calls[broker.calls.index("word_check_text_style") + 1 :] == []
    assert llm.calls == 0


@pytest.mark.asyncio
@pytest.mark.unit
async def test_agent_aborts_immediately_on_document_switched(monkeypatch, tmp_path):
    agent, broker, llm = _build_agent(
        monkeypatch, tmp_path, fail_on="word_scan_identity_clues", error=_DOCUMENT_SWITCHED_PLUGIN_TEXT
    )

    with pytest.raises(BlindCheckDocumentStateChanged) as exc_info:
        await agent.run_blind_check()

    assert exc_info.value.cancel_reason == DOCUMENT_SWITCHED
    # 改前：失败后还会再发 4 个工具调用 + 1 次 LLM
    assert broker.calls[broker.calls.index("word_scan_identity_clues") + 1 :] == []
    assert llm.calls == 0


@pytest.mark.asyncio
@pytest.mark.unit
async def test_agent_aborts_when_overview_itself_is_stale(monkeypatch, tmp_path):
    agent, broker, llm = _build_agent(
        monkeypatch, tmp_path, fail_on="word_get_overview", error=_SNAPSHOT_STALE_PLUGIN_TEXT
    )

    with pytest.raises(BlindCheckDocumentStateChanged):
        await agent.run_blind_check()

    assert broker.calls == ["word_get_overview"]
    assert llm.calls == 0


@pytest.mark.asyncio
@pytest.mark.unit
async def test_ordinary_tool_failure_does_not_abort(monkeypatch, tmp_path):
    """超时不是文档状态变化：任务照常走完（降级为 unknown），不被当成取消。"""
    agent, broker, llm = _build_agent(
        monkeypatch, tmp_path, fail_on="word_check_text_style", error="VSTO 工具调用超时，文档可能已关闭或页面未连接"
    )

    result = await agent.run_blind_check()

    assert result["summary"]["overall"] in {"fail", "unknown"}
    assert len(broker.calls) > broker.calls.index("word_check_text_style") + 1


@pytest.mark.asyncio
@pytest.mark.unit
async def test_research_phase_tool_hit_is_also_an_abort(monkeypatch, tmp_path):
    """研判阶段 LLM 自己调工具撞上文档状态失败：守卫置位取消事件，Mini-Agent 收尾后抛出。"""
    import backend.services.usage_recorder as usage_recorder
    from backend.agent import blind_check_agent as agent_module

    broker = _RecordingBroker(None)
    llm_with_tool_call = _LLMCallingOneTool(broker, "word_check_text_style", _SNAPSHOT_STALE_PLUGIN_TEXT)
    monkeypatch.setattr(agent_module, "VstoToolBroker", lambda **_kwargs: broker)
    monkeypatch.setattr(agent_module, "create_llm_client", lambda **_kwargs: llm_with_tool_call)
    monkeypatch.setattr(usage_recorder, "instrument_llm_client", lambda client: client)
    monkeypatch.setattr(broker_module, "_redis_client", lambda: None)
    from backend.config import get_settings

    # workspace_path 是只读 property；改它底层的 workspace_dir 字段（绝对路径原样返回）
    monkeypatch.setattr(get_settings(), "workspace_dir", tmp_path)
    agent = agent_module.BlindCheckAgent(
        task_id="task-1",
        tool_session_id="session-1",
        requirement_text=_REQUIREMENT,
        session_factory=None,
        cancel_event=__import__("asyncio").Event(),
    )

    with pytest.raises(BlindCheckDocumentStateChanged) as exc_info:
        await agent.run_blind_check()

    assert exc_info.value.cancel_reason == SNAPSHOT_STALE
    # 守卫拦下后不再调第二次 LLM
    assert llm_with_tool_call.llm_calls_after_tool <= 1


class _LLMCallingOneTool:
    """第一次 generate 让模型去调指定工具（Mini-Agent 读 tc.function.name/arguments）。"""

    def __init__(self, broker, tool_name, error):
        self._broker = broker
        self._tool_name = tool_name
        self._error = error
        self._armed = False
        self.generate_calls = 0

    async def generate(self, messages=None, tools=None):
        self.generate_calls += 1
        if not self._armed:
            self._armed = True
            # 确定性阶段全成功；接下来研判阶段模型自己调的这一次工具才失败
            self._broker.fail_on = self._tool_name
            self._broker.error = self._error
            # Message.tool_calls 是 pydantic 模型，必须给真的 ToolCall（SimpleNamespace 过不了校验）。
            # 参数必须与确定性阶段真正不同（这里是另一个字号）：分块工具对「维度是已扫过的
            # 全文结果的子集」的调用会直接复用结果、不再调插件，那次失败就触发不到了。
            from mini_agent.schema.schema import FunctionCall, ToolCall

            function = FunctionCall(
                name=self._tool_name, arguments={"snapshot_id": "snap-1", "expected_size_pt": 12}
            )
            tool_call = ToolCall(id="call-1", type="function", function=function)
            return SimpleNamespace(
                content="",
                thinking=None,
                tool_calls=[tool_call],
                finish_reason="tool_calls",
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            )
        return SimpleNamespace(
            content=json.dumps({"summary": {"overall": "pass"}, "findings": []}),
            thinking=None,
            tool_calls=None,
            finish_reason="stop",
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=10, total_tokens=20),
        )


@pytest.mark.asyncio
@pytest.mark.unit
async def test_research_phase_tool_hit_is_also_an_abort(monkeypatch, tmp_path):
    """研判阶段 LLM 自己调工具撞上文档状态失败：守卫置位取消事件，Mini-Agent 收尾后抛出。

    Mini-Agent 在 tool.execute() 外套了 except Exception，工具里抛不出去；守卫靠的是
    「每次工具执行之后检查 cancel_event」这个钩子。
    """
    import asyncio

    import backend.services.usage_recorder as usage_recorder
    from backend.agent import blind_check_agent as agent_module
    from backend.config import get_settings

    broker = _RecordingBroker(None)
    llm = _LLMCallingOneTool(broker, "word_check_text_style", _SNAPSHOT_STALE_PLUGIN_TEXT)
    monkeypatch.setattr(agent_module, "VstoToolBroker", lambda **_kwargs: broker)
    monkeypatch.setattr(agent_module, "create_llm_client", lambda **_kwargs: llm)
    monkeypatch.setattr(usage_recorder, "instrument_llm_client", lambda client: client)
    # workspace_path 是只读 property；改它底层的 workspace_dir 字段（绝对路径原样返回）
    monkeypatch.setattr(get_settings(), "workspace_dir", tmp_path)
    agent = agent_module.BlindCheckAgent(
        task_id="task-1",
        tool_session_id="session-1",
        requirement_text=_REQUIREMENT,
        session_factory=None,
        cancel_event=asyncio.Event(),
    )

    with pytest.raises(BlindCheckDocumentStateChanged) as exc_info:
        await agent.run_blind_check()

    assert exc_info.value.cancel_reason == SNAPSHOT_STALE
    assert exc_info.value.tool_name == "word_check_text_style"
    assert agent.cancel_event.is_set()


# ---------------------------------------------------------------------------
# 4. Celery 侧：落库与不覆盖
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_celery_writes_user_cancel_only_for_user_signal():
    task = _task(status="running")
    assert _settle_cancelled_task(task, user_cancelled=True) is True
    assert task.status == "cancelled"
    assert task.cancel_reason == USER
    assert task.error_message == USER_CANCELLED_MESSAGE


@pytest.mark.unit
def test_celery_keeps_what_the_api_already_wrote_for_stop_signal():
    """「会话已关闭」被记成「用户取消」的直接原因：这里此前无条件覆盖。"""
    task = _task(
        status="cancelled", cancel_reason=SESSION_CLOSED, error_message=SESSION_CLOSED_MESSAGE, completed_at=utc_now()
    )
    assert _settle_cancelled_task(task, user_cancelled=False) is False  # 已就绪，不需要提交
    assert task.cancel_reason == SESSION_CLOSED
    assert task.error_message == SESSION_CLOSED_MESSAGE


@pytest.mark.unit
def test_celery_keeps_snapshot_stale_written_by_api_even_for_user_signal():
    """接口已写了更具体的原因，用户随后又点了取消：不覆盖。"""
    task = _task(status="cancelled", cancel_reason=SNAPSHOT_STALE, error_message=SNAPSHOT_STALE_MESSAGE)
    _settle_cancelled_task(task, user_cancelled=True)
    assert task.cancel_reason == SNAPSHOT_STALE
    assert task.error_message == SNAPSHOT_STALE_MESSAGE


@pytest.mark.unit
def test_stop_signal_without_api_write_falls_back_to_session_closed_not_user():
    """Redis 信号早到、接口还没落库：按页面关闭处理，不记到用户头上。"""
    task = _task(status="running")
    assert _settle_cancelled_task(task, user_cancelled=False) is True
    assert task.cancel_reason == SESSION_CLOSED
    assert task.error_message == SESSION_CLOSED_MESSAGE


@pytest.mark.unit
def test_celery_never_rewrites_a_finished_task():
    for status in ("completed", "failed"):
        task = _task(status=status)
        assert _settle_cancelled_task(task, user_cancelled=True) is False
        assert task.status == status


@pytest.mark.asyncio
@pytest.mark.unit
async def test_document_state_changed_branch_of_the_celery_task(monkeypatch):
    """_run_blind_check 捕获 BlindCheckDocumentStateChanged 的分支：cancelled + reason。"""
    task = _task(status="running")
    # claim 已打桩；之后任务启动前会查工具会话，再查任务行
    user = SimpleNamespace(external_user_id="ext-1", username="tester", enterprise_name=None, interior_user=False)
    db = _FakeDb(
        {"vsto_tool_sessions": [_session()], "blind_check_tasks": [task], "users": [user]}
    )
    engine = SimpleNamespace(dispose=_async_value(None))
    monkeypatch.setattr(tasks_module, "_new_session_factory", lambda: (_DbFactory(db), engine))
    published = []
    monkeypatch.setattr(tasks_module, "_publish", lambda _t, event_type, data: published.append((event_type, data)))

    async def _claim(db, *, task_kind, task_id):
        return task

    class _Agent:
        """整个 agent 类打桩：真构造函数会 create_llm_client（需要 API key）。"""

        def __init__(self, **_kwargs):
            pass

        async def run_blind_check(self):
            raise BlindCheckDocumentStateChanged(SNAPSHOT_STALE, "word_check_text_style", _SNAPSHOT_STALE_PLUGIN_TEXT)

    monkeypatch.setattr("backend.services.task_lifecycle.claim_task_for_execution", _claim)
    monkeypatch.setattr("backend.services.task_lifecycle.finalize_task_usage", _async_value(True))
    monkeypatch.setattr("backend.services.usage_context.reset_usage_context", lambda _token: None)
    monkeypatch.setattr("backend.services.usage_context.set_usage_context", lambda _ctx: "token")
    monkeypatch.setattr(tasks_module, "clear_blind_check_cancelled", lambda _task_id: None)
    monkeypatch.setattr(tasks_module, "is_blind_check_cancelled", lambda _task_id: False)
    monkeypatch.setattr(tasks_module, "BlindCheckAgent", _Agent)

    result = await tasks_module._run_blind_check("task-1")

    assert result == {"status": "cancelled", "cancel_reason": SNAPSHOT_STALE}
    assert task.status == "cancelled"
    assert task.cancel_reason == SNAPSHOT_STALE
    assert task.error_message == SNAPSHOT_STALE_MESSAGE
    assert task.completed_at is not None
    # 页面收到的是 cancelled + 原因，不是 failed
    assert published[-1] == (
        "status",
        {"status": "cancelled", "cancel_reason": SNAPSHOT_STALE, "message": SNAPSHOT_STALE_MESSAGE},
    )


# ---------------------------------------------------------------------------
# 5. 中止信号：cancel 与 stop
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_user_cancel_signal_stops_and_reads_as_user_cancel(fake_redis):
    set_blind_check_cancelled("task-1")
    assert is_blind_check_cancelled("task-1") is True
    assert tasks_module._read_signal("task-1") == SIGNAL_CANCEL
    assert fake_redis.store[f"{tasks_module._CANCEL_PREFIX}task-1"] == SIGNAL_CANCEL


@pytest.mark.unit
def test_stop_signal_stops_but_is_not_user_cancel(fake_redis):
    stop_blind_check("task-1")
    assert is_blind_check_cancelled("task-1") is True
    assert tasks_module._read_signal("task-1") == SIGNAL_STOP


@pytest.mark.unit
def test_legacy_value_one_still_stops_and_counts_as_user_cancel(fake_redis):
    """发布瞬间在途任务的键值是旧值 "1"：行为必须与改前一致。"""
    fake_redis.store[f"{tasks_module._CANCEL_PREFIX}task-1"] = "1"
    assert is_blind_check_cancelled("task-1") is True
    assert tasks_module._read_signal("task-1") in {SIGNAL_CANCEL, tasks_module._LEGACY_SIGNAL}


@pytest.mark.unit
def test_signal_key_is_shared_and_last_write_wins(fake_redis):
    """同一个键前缀、值区分——不是两个键，避免两处状态不一致。"""
    set_blind_check_cancelled("task-1")
    stop_blind_check("task-1")
    assert list(fake_redis.store) == [f"{tasks_module._CANCEL_PREFIX}task-1"]
    assert tasks_module._read_signal("task-1") == SIGNAL_STOP


@pytest.mark.unit
def test_no_signal_means_not_cancelled(fake_redis):
    assert is_blind_check_cancelled("task-unknown") is False
    assert tasks_module._read_signal("task-unknown") is None


@pytest.mark.unit
def test_local_fallback_when_redis_is_unavailable(monkeypatch):
    """没有 Redis 时只剩进程内集合：同进程仍能停手，按 stop 处理（不记到用户头上）。"""
    monkeypatch.setattr(tasks_module, "_redis", lambda: None)
    tasks_module._stop_local.clear()
    try:
        stop_blind_check("task-1")
        assert is_blind_check_cancelled("task-1") is True
        assert tasks_module._read_signal("task-1") == SIGNAL_STOP
        tasks_module.clear_blind_check_cancelled("task-1")
        assert is_blind_check_cancelled("task-1") is False
    finally:
        tasks_module._stop_local.clear()


@pytest.mark.unit
def test_redis_write_failure_still_records_locally(monkeypatch, caplog):
    """Redis 写失败不丢信号：记进程内集合并打 WARNING。"""
    import logging

    monkeypatch.setattr(tasks_module, "_redis", lambda: _DeadRedis())
    tasks_module._stop_local.clear()
    try:
        with caplog.at_level(logging.WARNING, logger="backend.tasks.blind_check_tasks"):
            stop_blind_check("task-1")
        assert "task-1" in tasks_module._stop_local
        assert any("could not reach Redis" in record.getMessage() for record in caplog.records)
    finally:
        tasks_module._stop_local.clear()


@pytest.mark.unit
def test_local_set_is_not_polluted_when_redis_write_succeeds(fake_redis):
    """Redis 正常时不往进程内集合里塞——API 进程长驻，否则会无限增长。"""
    stop_blind_check("task-1")
    assert tasks_module._stop_local == set()


# ---------------------------------------------------------------------------
# 6. 旧数据兼容：没有 cancel_reason 的历史行
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_legacy_row_without_cancel_reason_attribute_is_readable():
    """迁移前的旧行：对象上没有该属性，getattr 兜底，不报错。"""
    row = _legacy_task_row()
    assert waived_cancel_reason(row) is None
    assert cancel_module.cancelled_task_payload(row) == {"status": "cancelled"}
    assert cancel_module.message_for_cancel_reason(None) == USER_CANCELLED_MESSAGE
    apply_cancel_reason(row, SESSION_CLOSED)
    assert row.cancel_reason == SESSION_CLOSED  # 旧行也能被补写原因


@pytest.mark.unit
def test_only_non_user_cancelled_tasks_are_waived():
    assert waived_cancel_reason(_task(status="cancelled", cancel_reason=SESSION_CLOSED)) == SESSION_CLOSED
    assert waived_cancel_reason(_task(status="cancelled", cancel_reason=SNAPSHOT_STALE)) == SNAPSHOT_STALE
    assert waived_cancel_reason(_task(status="cancelled", cancel_reason=DOCUMENT_SWITCHED)) == DOCUMENT_SWITCHED
    # 用户取消：照常计费
    assert waived_cancel_reason(_task(status="cancelled", cancel_reason=USER)) is None
    # 历史行 / 未知值：不减免
    assert waived_cancel_reason(_task(status="cancelled", cancel_reason=None)) is None
    assert waived_cancel_reason(_task(status="cancelled", cancel_reason="whatever")) is None
    # 看门狗把悬挂任务扫成 failed：不是 cancelled，即使带原因也不减免
    assert waived_cancel_reason(_task(status="failed", cancel_reason=SNAPSHOT_STALE)) is None
    assert waived_cancel_reason(_task(status="completed", cancel_reason=SNAPSHOT_STALE)) is None


# ---------------------------------------------------------------------------
# 7. 计费：非用户原因不扣费
# ---------------------------------------------------------------------------


def _billable_task(**overrides):
    values = {
        "id": "task-1",
        "user_id": "user-1",
        "status": "cancelled",
        "cancel_reason": SNAPSHOT_STALE,
        "billing_status": "pending",
        "billing_attempts": 0,
        "billing_error": None,
        "billing_settled_at": None,
        "billing_multiplier": Decimal("1"),
        "ocr_billing_multiplier": None,
        "usage_finalized_at": utc_now(),
        "document_name": "a.docx",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class _SettlementDb(_FakeDb):
    """settle_task_consumption 用到的全部查询，按表给出答案。"""

    def __init__(self, *, cost_yuan):
        super().__init__()
        self.cost_yuan = Decimal(cost_yuan)
        self.commits = 0

    async def execute(self, statement):
        text = str(statement).lower()
        if "blind_check_tasks" in text:
            return _ScalarResult(self.task)
        if "consumption_records" in text:
            return _ScalarResult(None)  # 尚无结算行
        if "ai_usage_records" in text:
            return _ScalarResult(Decimal("0") if "usage_type" in text else self.cost_yuan)
        if "user_wallets" in text:
            return _ScalarResult(
                SimpleNamespace(
                    user_id="user-1",
                    balance_wen=100,
                    points=0,
                    recharge_balance_points=Decimal("100"),
                    gift_balance_points=Decimal("0"),
                )
            )
        if "from users" in text:
            return _ScalarResult(SimpleNamespace(username="tester"))
        raise AssertionError(f"_SettlementDb 没有为这条查询准备结果: {text[:160]}")


def _settlement_stubs(monkeypatch, *, cost_yuan="2.000000"):
    """给 settle_task_consumption 打桩：假会话 + 记录 allocate_consumption 调用与新增行。"""
    allocate_calls: list = []
    db = _SettlementDb(cost_yuan=cost_yuan)

    async def _fake_allocate(_db, _wallet, **kwargs):
        allocate_calls.append(kwargs)
        return {
            "gift_used": Decimal("0"),
            "recharge_used": Decimal("5"),
            "earned_loyalty": 5,
            "before_recharge": Decimal("100"),
            "before_gift": Decimal("0"),
            "after_recharge": Decimal("95"),
            "after_gift": Decimal("0"),
            "folded_income": Decimal("5"),
            "weighted_unit_value": Decimal("1"),
        }

    monkeypatch.setattr(billing_module, "async_session_factory", _DbFactory(db))
    monkeypatch.setattr(billing_module, "allocate_consumption", _fake_allocate)
    monkeypatch.setattr(
        billing_module, "get_sales_config", _async_value(SimpleNamespace(sales_multiplier=Decimal("1"), ocr_multiplier=None))
    )
    return db, allocate_calls, db.added


@pytest.mark.asyncio
@pytest.mark.unit
async def test_waived_settlement_writes_record_with_cost_but_no_charge(monkeypatch):
    db, allocate_calls, added = _settlement_stubs(monkeypatch, cost_yuan="2.000000")
    db.task = _billable_task(cancel_reason=SNAPSHOT_STALE)

    record = await billing_module.settle_task_consumption("blind_check", "task-1", waived=True)

    assert record is not None
    assert record.sales_points == Decimal("0")
    assert record.consumed_wen == 0
    # 成本两列照常落真实值：成本核算口径完整
    assert record.cost_cny == Decimal("2.000000")
    assert record.cost_points > 0
    assert record.note == "系统原因中止，不计费"
    # 不建 allocation、不扣钱包（流水里没有 ai_check）
    assert allocate_calls == []
    added_types = [type(item).__name__ for item in added]
    assert "WalletTransaction" not in added_types
    assert "ConsumptionAllocation" not in added_types
    assert "ConsumptionRecord" in added_types
    assert db.task.billing_status == "settled"


@pytest.mark.asyncio
@pytest.mark.unit
async def test_qualifying_row_is_waived_by_default(monkeypatch):
    """两条结算入口（settle_task_billing / reconcile_task_billing）不传入参：
    行符合条件时自动减免——三条路径一致靠的是这一条。"""
    db, allocate_calls, added = _settlement_stubs(monkeypatch)
    db.task = _billable_task(cancel_reason=SESSION_CLOSED)

    record = await billing_module.settle_task_consumption("blind_check", "task-1")

    assert record.sales_points == Decimal("0")
    assert allocate_calls == []
    assert "WalletTransaction" not in [type(item).__name__ for item in added]


@pytest.mark.asyncio
@pytest.mark.unit
async def test_user_cancel_and_failures_are_still_billed(monkeypatch):
    """用户取消、历史行、真正的失败：照常计费——减免不能变成免单通道。"""
    cases = (
        ("cancelled", USER),
        ("cancelled", None),
        ("failed", SNAPSHOT_STALE),  # 看门狗把悬挂任务扫成 failed 后带上了原因
        ("completed", None),
    )
    for status, reason in cases:
        db, allocate_calls, added = _settlement_stubs(monkeypatch)
        db.task = _billable_task(status=status, cancel_reason=reason)

        record = await billing_module.settle_task_consumption("blind_check", "task-1")

        assert record.sales_points > 0, (status, reason)
        assert len(allocate_calls) == 1, (status, reason)
        assert "WalletTransaction" in [type(item).__name__ for item in added], (status, reason)
        assert record.note is None


@pytest.mark.asyncio
@pytest.mark.unit
async def test_waived_flag_cannot_force_a_waiver_on_a_non_qualifying_row(monkeypatch):
    """调用方传错：对用户取消的任务传 waived=True，行判定拦住，照常计费。"""
    db, allocate_calls, added = _settlement_stubs(monkeypatch)
    db.task = _billable_task(cancel_reason=USER)

    record = await billing_module.settle_task_consumption("blind_check", "task-1", waived=True)

    assert record.sales_points > 0
    assert len(allocate_calls) == 1


@pytest.mark.asyncio
@pytest.mark.unit
async def test_explicit_waived_false_disables_auto_waiver(monkeypatch):
    db, allocate_calls, added = _settlement_stubs(monkeypatch)
    db.task = _billable_task(cancel_reason=SNAPSHOT_STALE)

    record = await billing_module.settle_task_consumption("blind_check", "task-1", waived=False)

    assert record.sales_points > 0
    assert len(allocate_calls) == 1


@pytest.mark.asyncio
@pytest.mark.unit
async def test_waived_is_rejected_for_other_task_kinds():
    with pytest.raises(ValueError, match="not supported for task kind"):
        await billing_module.settle_task_consumption("review", "task-1", waived=True)


def _async_value(value):
    async def _value(*_args, **_kwargs):
        return value

    return _value
