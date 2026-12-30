"""方案化流程：发起检查与执行侧按来源分流（任务 06，doc/workspace/49-blind-check-web-scheme.md §4.8）。

``POST /api/blind-check/scheme/tasks``：校验待检文档、按 ``raw`` 重新规范化检查项、落方案快照、
余额预检、同文档单任务、``channel=web``、走既有派发通道。执行侧（``run_blind_check``）对
web / plugin 来源调服务端检查引擎（任务 07 接入；引擎本体的测试在 test_blind_check_engine_*.py），
``plugin_legacy`` 仍走原来的插件流程。引擎不调模型、不调 OCR——零用量即零扣点。

纯单测：TestClient + 覆盖依赖的假会话 / 假用户；检测项目录换成内存 schema，规范化用的是真函数；
余额预检、派发、用量写入全部打桩。不连库、不连 Redis、不碰 Celery。
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.api import blind_check as blind_check_api
from backend.api import deps
from backend.api.blind_check import IN_PROGRESS_STATUSES, router as blind_check_router
from backend.api.documents import (
    BLIND_CHECK_DOC_SOURCE,
    BLIND_CHECK_DOC_STATUS,
    BLIND_CHECK_DOC_TYPE,
)
from backend.models import BlindCheckTask
from backend.models.billing import TaskDispatchOutbox
from backend.models.blind_check_task import CHANNEL_PLUGIN, CHANNEL_PLUGIN_LEGACY, CHANNEL_WEB
from backend.schemas.blind_check import BlindCheckTaskResponse
from backend.schemas.blind_check_scheme import SchemeSnapshot
from backend.services import billing as billing_module
from backend.services import task_lifecycle as lifecycle_module
from backend.services import usage_context as usage_context_module
from backend.services import usage_recorder as usage_recorder_module
from backend.services.billing import split_sales_points
from backend.services import blind_check_engine as engine_module
from backend.services.blind_check_cancel import waived_cancel_reason
from backend.tasks import blind_check_tasks as tasks_module
from backend.tasks.blind_check_tasks import _task_channel
from backend.utils.time_utils import utc_now

pytestmark = pytest.mark.unit

USER_ID = "user-1"
DOCUMENT_ID = "0195a5b6-5f0a-7e6e-9c4a-2f1f6f0f8a11"

# 内存里的检测项目录（与任务 02 的 schema 同构）；取值规范化跑的是真函数
SCHEMA = {
    "rule_schema": {
        "body": {
            "label": "正文",
            "fields": [
                {"key": "font_names", "label": "正文字体", "type": "font", "level": "fatal"},
                {
                    "key": "size_half_points",
                    "label": "正文字号",
                    "type": "select",
                    "level": "normal",
                    "options": [["21", "一号"], ["28", "四号"]],
                },
                {
                    "key": "align",
                    "label": "正文对齐方式",
                    "type": "select",
                    "level": "normal",
                    "options": [["left", "左对齐"], ["justify", "两端对齐"]],
                },
            ],
        },
        "paragraph": {
            "label": "段落",
            "fields": [
                {
                    "key": "line_spacing",
                    "label": "行距",
                    "type": "select",
                    "level": "normal",
                    "options": [["exact25", "固定值25磅"], ["auto15", "1.5倍行距"]],
                },
                {"key": "first_line_indent_chars", "label": "首行缩进", "type": "num", "unit": "字符", "level": "normal"},
            ],
        },
        "pagesetup": {
            "label": "页面设置",
            "fields": [{"key": "margin_top_cm", "label": "页上边距", "type": "num", "unit": "厘米", "level": "normal"}],
        },
    }
}


# ---------------------------------------------------------------------------
# 假件
# ---------------------------------------------------------------------------


class _Rows(list):
    def all(self):
        return list(self)


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value

    def scalar_one(self):
        return self.value

    def scalars(self):
        return _Rows(self.value) if isinstance(self.value, list) else self.value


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


def _async_value(value):
    async def _value(*_args, **_kwargs):
        return value

    return _value


class _StartDb:
    """发起接口只会查两张表：documents（待检文档）、blind_check_tasks（进行中的检查）；查别的即测试失败。"""

    def __init__(self, *, document, active=None):
        self.document = document
        self.active = active
        self.added = []
        self.commits = 0
        self.rollbacks = 0
        self.statements = []

    async def execute(self, statement):
        text = str(statement).lower()
        self.statements.append(statement)
        if "from documents" in text:
            return _Result(self.document)
        if "from blind_check_tasks" in text:
            return _Result(self.active)
        raise AssertionError(f"发起接口不该查这张表: {text[:160]}")

    def add(self, value):
        self.added.append(value)

    async def flush(self):
        for index, value in enumerate(self.added, start=1):
            if getattr(value, "id", None) is None and hasattr(value, "__tablename__"):
                # 列默认值在 flush 时才生效（真会话的行为）
                value.id = f"row-{index}"
                value.created_at = utc_now()

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def refresh(self, _value):
        pass


def _where_sql(statement) -> str:
    compiled = statement.compile(compile_kwargs={"literal_binds": True})
    sql = str(compiled)
    assert "WHERE" in sql, sql
    return " ".join(sql.split("WHERE", 1)[1].split())


def _item(key: str, raw, *, group: str = "body", **overrides) -> dict:
    values = {
        "group_key": group,
        "item_key": key,
        "raw": raw,
        "source": {"kind": "official", "scheme_id": "07-1", "quote": "正文采用宋体四号", "where": "第 4 页（三）"},
    }
    values.update(overrides)
    return values


def _payload(**overrides) -> dict:
    values = {
        "document_id": DOCUMENT_ID,
        "name": "示例方案",
        "source_kind": "official",
        "official_scheme_id": "07-1",
        "items": [
            _item("font_names", "宋体"),
            _item("size_half_points", "四号"),
            _item("line_spacing", "固定值25磅", group="paragraph"),
        ],
    }
    values.update(overrides)
    return values


def _document(tmp_path, **overrides):
    file = tmp_path / "bid.docx"
    file.write_bytes(b"PK\x03\x04content")
    values = {
        "id": DOCUMENT_ID,
        "owner_user_id": USER_ID,
        "project_id": None,
        "source": BLIND_CHECK_DOC_SOURCE,
        "doc_type": BLIND_CHECK_DOC_TYPE,
        "status": BLIND_CHECK_DOC_STATUS,
        "original_filename": "投标文件.docx",
        "file_path": str(file),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _tasks(db) -> list[BlindCheckTask]:
    return [value for value in db.added if isinstance(value, BlindCheckTask)]


@pytest.fixture
def catalog(monkeypatch):
    """检测项目录换成内存 schema：_load_catalog 与规范化都走真代码，只是不读本机文件。"""
    monkeypatch.setattr(blind_check_api, "load_schema", lambda: SCHEMA)


@pytest.fixture
def lifecycle(monkeypatch):
    """余额预检 / 免费发起授权 / 派发打桩（不碰钱包、不碰 Celery），并记录调用。add_task_dispatch 保持原样。

    任务 35 起发起有两条预检：全免费的方案走 authorize_free_task_start（记到 authorize_free），
    其余走 authorize_billable_task_start（记到 authorize）。"""
    calls = SimpleNamespace(authorize=[], authorize_free=[], dispatch=[])
    # 各功能的专属倍率都不设：multiplier_for_task 回落到全局倍率 4（暗标专属倍率另有一条测试）
    sales_config = SimpleNamespace(
        sales_multiplier=Decimal("4"),
        ocr_multiplier=None,
        review_multiplier=None,
        duplicate_multiplier=None,
        blind_check_multiplier=None,
        bid_draft_multiplier=None,
        polish_multiplier=None,
        bid_wizard_qa_multiplier=None,
        bid_wizard_index_multiplier=None,
        bid_wizard_write_multiplier=None,
    )

    async def _authorize(db, *, user_id, operation_name, max_active_tasks=None):
        calls.authorize.append((user_id, operation_name))
        return sales_config

    async def _authorize_free(db, *, user_id):
        calls.authorize_free.append(user_id)
        return sales_config

    async def _dispatch(outbox_id):
        calls.dispatch.append(outbox_id)
        return True

    monkeypatch.setattr(lifecycle_module, "authorize_billable_task_start", _authorize)
    monkeypatch.setattr(lifecycle_module, "authorize_free_task_start", _authorize_free)
    monkeypatch.setattr(lifecycle_module, "dispatch_task_outbox", _dispatch)
    return calls


def _client(db, *, user_id: str = USER_ID) -> TestClient:
    app = FastAPI()
    app.include_router(blind_check_router, prefix="/api")
    app.dependency_overrides[deps.get_db_session] = lambda: db
    app.dependency_overrides[deps.get_current_active_user] = lambda: SimpleNamespace(id=user_id)
    return TestClient(app)


def _start(client: TestClient, payload: dict | None = None):
    return client.post("/api/blind-check/scheme/tasks", json=payload or _payload())


# ---------------------------------------------------------------------------
# 1. 发起成功：web 任务、方案快照、派发
# ---------------------------------------------------------------------------


def test_start_creates_a_web_task_with_a_server_normalized_snapshot(tmp_path, catalog, lifecycle):
    db = _StartDb(document=_document(tmp_path))
    payload = _payload(
        name="  示例方案  ",
        source_kind="paste",
        official_scheme_id=None,
        requirement_text="正文采用宋体四号，行距固定值25磅",
        items=[
            _item("font_names", "宋体、仿宋-GB2312"),
            # 客户端就算夹带机器值也不收：value / display 只认服务端算出来的
            _item("size_half_points", "四号", value="伪造的值", display="伪造的展示"),
            _item("line_spacing", "固定值25磅", group="paragraph"),
            _item("align", "两端对齐", enabled=False),
            # 单位换算过：规范化给出不阻塞的提示，提示要跟着进快照
            _item("margin_top_cm", "25毫米", group="pagesetup", note="图形、表格除外"),
        ],
    )

    response = _start(_client(db), payload)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["channel"] == CHANNEL_WEB
    assert body["tool_session_id"] is None and body["status"] == "created"
    assert body["scheme_id"] is None and body["scheme_name"] == "示例方案"
    assert body["document_id"] == DOCUMENT_ID and body["document_name"] == "投标文件.docx"
    assert body["requirement_text"] == "正文采用宋体四号，行距固定值25磅"
    assert body["snapshot_id"] is None and body["scope"] is None and body["document_revision"] is None

    tasks, outboxes = _tasks(db), [v for v in db.added if isinstance(v, TaskDispatchOutbox)]
    assert len(tasks) == 1 and len(outboxes) == 1
    task = tasks[0]
    # 计费标记（任务 35）：这个方案全是确定性检查项 → free；响应与快照里是同一个值，模型属性直接读快照
    assert body["billing"] == {"mode": "free"} and task.billing == {"mode": "free"}
    assert task.scheme_snapshot["billing"] == {"mode": "free"}
    # 全免费的方案不比余额：走的是免费发起授权，付费预检一次都没调（零余额用户也能到这里）
    assert lifecycle.authorize_free == [USER_ID] and lifecycle.authorize == []
    assert task.channel == CHANNEL_WEB and task.tool_session_id is None and task.status == "created"
    assert task.user_id == USER_ID and task.document_id == DOCUMENT_ID
    assert task.scheme_id is None and task.scheme_name == "示例方案"
    assert task.document_key is None and task.document_revision is None and task.snapshot_id is None
    # 计费快照：沿用暗标倍率与 OCR 倍率的取法（预检返回的配置）
    assert task.billing_multiplier == Decimal("4") and task.ocr_billing_multiplier is None
    assert task.billing_status == "pending"

    # 方案快照是一个 SchemeSnapshot 对象（JSON 列），能原样往返
    assert isinstance(task.scheme_snapshot, dict)
    json.dumps(task.scheme_snapshot, ensure_ascii=False)
    snapshot = SchemeSnapshot.model_validate(task.scheme_snapshot)
    assert snapshot.name == "示例方案" and snapshot.source_kind == "paste"
    assert snapshot.official_scheme_id is None
    assert snapshot.billing is not None and snapshot.billing.mode == "free"
    assert snapshot.requirement_text == "正文采用宋体四号，行距固定值25磅"
    fonts, size, spacing, align, margin = snapshot.items
    assert fonts.value == ["宋体", "仿宋_GB2312"] and fonts.display == "宋体、仿宋_GB2312"
    assert fonts.group_label == "正文" and fonts.label == "正文字体"
    assert size.value == 28 and size.display == "四号（14磅）"
    assert spacing.value == {"rule": "exact", "pt": 25.0} and spacing.display == "固定值25磅"
    assert spacing.group_label == "段落" and spacing.label == "行距"
    assert align.value == "justify" and align.display == "两端对齐"
    # 停用项、出处都原样进快照；检查项不分等级，等级只由服务端记（一律废标项）
    assert align.enabled is False and align.level == "fatal" and align.level_source == "scheme"
    assert fonts.source.scheme_id == "07-1" and fonts.source.where == "第 4 页（三）"
    # 补充说明原样保留；规范化提示（单位已换算）随项落库，不阻塞发起
    assert margin.note == "图形、表格除外" and margin.value == 2.5 and margin.display == "2.5厘米"
    assert margin.warnings == ["单位「毫米」已换算成厘米"]
    assert fonts.warnings == []

    # 同一条派发通道：outbox 行与任务同事务写入，celery_task_id 回填，提交后派发一次
    outbox = outboxes[0]
    assert outbox.task_kind == "blind_check" and outbox.task_id == task.id and outbox.status == "pending"
    assert task.celery_task_id == outbox.celery_task_id
    # 启用的检查项都是读 docx 即可判定的（deterministic）：计费标记 free，走免费发起授权、不做余额预检（任务 35）
    assert lifecycle.authorize == [] and lifecycle.authorize_free == [USER_ID]
    assert lifecycle.dispatch == [outbox.id]
    assert db.commits == 1 and db.rollbacks == 0


def test_official_scheme_without_pasted_text_stores_empty_requirement_text(tmp_path, catalog, lifecycle):
    db = _StartDb(document=_document(tmp_path))

    response = _start(_client(db))

    assert response.status_code == 201, response.text
    assert response.json()["requirement_text"] == ""
    task = _tasks(db)[0]
    assert task.requirement_text == ""  # 列非空：没有粘贴原文时存空串
    assert task.scheme_id == "07-1" and task.scheme_name == "示例方案"
    snapshot = SchemeSnapshot.model_validate(task.scheme_snapshot)
    assert snapshot.source_kind == "official" and snapshot.official_scheme_id == "07-1"
    assert snapshot.requirement_text is None


def test_empty_requirement_text_is_accepted_by_the_response_model():
    """响应模型不能因为空串报错：web 任务没有粘贴原文时落库的就是 ""。"""
    response = BlindCheckTaskResponse.model_validate(
        {
            "id": "t1",
            "tool_session_id": None,
            "requirement_text": "",
            "document_name": "投标文件.docx",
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
            "channel": CHANNEL_WEB,
            "document_id": DOCUMENT_ID,
        }
    )
    assert response.requirement_text == "" and response.channel == CHANNEL_WEB


def test_paid_scheme_takes_the_balance_precheck_and_records_paid(monkeypatch, tmp_path, catalog, lifecycle):
    """含要用模型的检查项（付费方案）：照旧走余额预检（authorize_billable_task_start），不碰免费授权；
    快照与响应里的 billing 是 paid。"""
    monkeypatch.setattr(blind_check_api, "classify_support_mode", lambda _item_key: "semantic")
    db = _StartDb(document=_document(tmp_path))

    response = _start(_client(db))

    assert response.status_code == 201, response.text
    assert response.json()["billing"] == {"mode": "paid"}
    assert lifecycle.authorize == [(USER_ID, "暗标检查")] and lifecycle.authorize_free == []
    assert _tasks(db)[0].scheme_snapshot["billing"] == {"mode": "paid"}


# ---------------------------------------------------------------------------
# 2. 文档：归属、类型、文件
# ---------------------------------------------------------------------------


def test_document_must_exist_and_belong_to_the_current_user(tmp_path, catalog, lifecycle):
    missing = _StartDb(document=None)
    response = _start(_client(missing))
    assert response.status_code == 404
    not_found_message = response.json()["detail"]

    foreign = _StartDb(document=_document(tmp_path, owner_user_id="user-2"))
    response = _start(_client(foreign))
    assert response.status_code == 404
    # 与不存在同一句：不泄露别人的文档 id
    assert response.json()["detail"] == not_found_message == "待检文档不存在或无权访问，请重新上传"
    assert missing.added == [] and foreign.added == [] and lifecycle.authorize == []


@pytest.mark.parametrize(
    ("overrides", "why"),
    [
        ({"doc_type": "tender", "source": "web", "status": "pending"}, "标书检查页的草稿"),
        ({"source": "api"}, "开放通道的文档"),
        ({"status": "failed", "file_path": "rejected:file-format-mismatch"}, "上传被拒的留痕行"),
    ],
)
def test_document_must_be_a_blind_check_upload(tmp_path, catalog, lifecycle, overrides, why):
    db = _StartDb(document=_document(tmp_path, **overrides))

    response = _start(_client(db))

    assert response.status_code == 422, why
    assert "不是暗标检查的待检文档" in response.json()["detail"]
    assert db.added == [] and lifecycle.authorize == []


def test_document_whose_file_is_gone_cannot_start_a_check(tmp_path, catalog, lifecycle):
    document = _document(tmp_path)
    Path(document.file_path).unlink()
    db = _StartDb(document=document)

    response = _start(_client(db))

    assert response.status_code == 422
    assert "文件已不存在" in response.json()["detail"]
    assert db.added == [] and lifecycle.authorize == []


# ---------------------------------------------------------------------------
# 3. 检查项：启用、规范化失败定位、目录外、重复、超界
# ---------------------------------------------------------------------------


def test_start_requires_at_least_one_enabled_item(tmp_path, catalog, lifecycle):
    db = _StartDb(document=_document(tmp_path))

    response = _start(_client(db), _payload(items=[_item("font_names", "宋体", enabled=False)]))

    assert response.status_code == 422
    assert response.json()["detail"] == "至少启用一个检查项才能发起检查"
    assert db.added == [] and lifecycle.authorize == []  # 入参不合法时不锁钱包


def test_blank_scheme_name_and_oversized_scheme_id_are_rejected(tmp_path, catalog, lifecycle):
    db = _StartDb(document=_document(tmp_path))
    client = _client(db)

    assert _start(client, _payload(name="   ")).status_code == 422
    assert _start(client, _payload(official_scheme_id="x" * 37)).status_code == 422

    assert db.added == [] and lifecycle.authorize == []


def test_normalization_failure_points_at_the_offending_item(tmp_path, catalog, lifecycle):
    db = _StartDb(document=_document(tmp_path))
    payload = _payload(items=[_item("font_names", "宋体"), _item("size_half_points", "随便写写", group="body")])

    response = _start(_client(db), payload)

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail.startswith("第 2 项「正文·正文字号」的要求无法识别：")
    assert "无法识别的字号" in detail
    assert db.added == [] and lifecycle.authorize == []


def test_disabled_items_are_normalized_too(tmp_path, catalog, lifecycle):
    """快照里每一项都要有完整形态：停用项的要求认不出，同样指出是第几项。"""
    db = _StartDb(document=_document(tmp_path))
    payload = _payload(items=[_item("font_names", "宋体"), _item("size_half_points", "随便写写", enabled=False)])

    response = _start(_client(db), payload)

    assert response.status_code == 422
    assert "第 2 项" in response.json()["detail"]
    assert db.added == []


def test_items_outside_the_catalog_are_rejected(tmp_path, catalog, lifecycle):
    db = _StartDb(document=_document(tmp_path))

    response = _start(_client(db), _payload(items=[_item("font_names", "宋体"), _item("nope", "x")]))

    assert response.status_code == 422
    assert response.json()["detail"] == "第 2 项（body.nope）不在检测项目录里，请删除后再发起"
    assert db.added == []


def test_same_item_twice_is_rejected(tmp_path, catalog, lifecycle):
    db = _StartDb(document=_document(tmp_path))
    payload = _payload(items=[_item("font_names", "宋体"), _item("size_half_points", "四号"), _item("font_names", "仿宋")])

    response = _start(_client(db), payload)

    assert response.status_code == 422
    assert response.json()["detail"] == "第 3 项「正文·正文字体」与第 1 项是同一个检测项，请合并或删除其一"
    assert db.added == []


@pytest.mark.parametrize(
    ("item", "why"),
    [
        # 原文在上限内（≤ 1000 字），规范化后的展示串超过 CheckItem.display 的 500 字
        (_item("font_names", "、".join(f"字体{index}" for index in range(120))), "展示串过长"),
        # 几百位的数字：能解析，但超出浮点范围、进不了 JSON 列
        (_item("first_line_indent_chars", "9" * 400, group="paragraph"), "数值超界"),
    ],
)
def test_values_that_cannot_be_stored_are_rejected(tmp_path, catalog, lifecycle, item, why):
    assert len(item["raw"]) <= 1000
    db = _StartDb(document=_document(tmp_path))

    response = _start(_client(db), _payload(items=[item]))

    assert response.status_code == 422, why
    assert "过长或超出可处理的范围" in response.json()["detail"]
    assert db.added == []


def test_unreadable_catalog_is_a_readable_503(monkeypatch, tmp_path):
    def _missing():
        raise FileNotFoundError("platform_rule_schema.json")

    monkeypatch.setattr(blind_check_api, "load_schema", _missing)
    db = _StartDb(document=_document(tmp_path))

    response = _start(_client(db))

    assert response.status_code == 503
    assert response.json()["detail"] == "检测项目录暂不可用，请稍后重试"


# ---------------------------------------------------------------------------
# 4. 同文档单任务、余额预检
# ---------------------------------------------------------------------------


def test_same_document_cannot_have_two_in_progress_checks(tmp_path, catalog, lifecycle):
    active = SimpleNamespace(id="abcdef12-rest-of-the-id", status="running")
    db = _StartDb(document=_document(tmp_path), active=active)

    response = _start(_client(db))

    assert response.status_code == 409
    assert "已有一个暗标检查正在进行（abcdef12）" in response.json()["detail"]
    assert db.added == [] and db.commits == 0
    # 判定在预检之后：免费发起授权已调用（钱包行锁内，免费方案同样串行），没有创建任务
    assert lifecycle.authorize == [] and lifecycle.authorize_free == [USER_ID] and lifecycle.dispatch == []
    where = _where_sql(db.statements[1])
    assert f"blind_check_tasks.document_id = '{DOCUMENT_ID}'" in where
    assert "blind_check_tasks.status IN ('created', 'waiting_for_document', 'running')" in where
    assert IN_PROGRESS_STATUSES == ("created", "waiting_for_document", "running")


@pytest.mark.parametrize(
    ("code", "message", "expected"),
    [
        (402, {"code": "INSUFFICIENT_BALANCE", "message": "余额不足，请先充值后再发起暗标检查"}, 402),
        (409, {"code": "ACTIVE_BILLING_TASK_EXISTS", "message": "当前账号已有 AI 任务正在执行或结算"}, 409),
    ],
)
def test_balance_and_concurrency_gates_come_from_the_shared_precheck(
    monkeypatch, tmp_path, catalog, lifecycle, code, message, expected
):
    """含要用模型的检查项（付费方案）时：余额与账号级并发闸门沿用旧暗标创建流程的预检，它抛什么，接口就原样回什么。"""
    async def _reject(db, *, user_id, operation_name, max_active_tasks=None):
        raise HTTPException(status_code=code, detail=message)

    monkeypatch.setattr(lifecycle_module, "authorize_billable_task_start", _reject)
    # 付费方案：检查项都按语义类计（要用模型）——免费方案不走这条预检，见 test_blind_check_free_scheme.py
    monkeypatch.setattr(blind_check_api, "classify_support_mode", lambda _item_key: "semantic")
    db = _StartDb(document=_document(tmp_path))

    response = _start(_client(db))

    assert response.status_code == expected
    assert response.json()["detail"] == message
    assert db.added == [] and db.commits == 0
    assert lifecycle.authorize_free == []


def test_legacy_create_endpoint_is_unchanged(catalog):
    """旧创建接口仍要求工具会话与非空要求：方案化的入参打不进去，也到不了任何查询。"""
    db = _StartDb(document=None)
    client = _client(db)

    missing_session = client.post("/api/blind-check/tasks", json={"requirement_text": "正文宋体"})
    empty_text = client.post("/api/blind-check/tasks", json={"tool_session_id": "session-1", "requirement_text": ""})

    assert missing_session.status_code == 422 and empty_text.status_code == 422
    assert "tool_session_id" in json.dumps(missing_session.json()["detail"])
    assert db.statements == []


# ---------------------------------------------------------------------------
# 5. 执行侧：按来源分流
# ---------------------------------------------------------------------------


class _ChannelDb:
    """方案化分支用到的会话：只会被要求提交；出现任何查询都说明走进了旧流程。"""

    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1

    async def execute(self, statement):
        raise AssertionError(f"方案化分支不该查询: {str(statement)[:160]}")


@pytest.fixture
def celery_env(monkeypatch):
    """跑 _run_blind_check 的最小假件：会话工厂、Redis 信号、用量写入、agent 类全部打桩。"""
    db = _ChannelDb()
    engine = SimpleNamespace(dispose=_async_value(None))
    monkeypatch.setattr(tasks_module, "_new_session_factory", lambda: (_DbFactory(db), engine))
    monkeypatch.setattr(tasks_module, "clear_blind_check_cancelled", lambda _task_id: None)
    monkeypatch.setattr(tasks_module, "is_blind_check_cancelled", lambda _task_id: False)
    published: list = []
    monkeypatch.setattr(
        tasks_module, "_publish", lambda task_id, event_type, data: published.append((task_id, event_type, data))
    )

    finalized: list = []

    async def _finalize(task_kind, task_id):
        finalized.append((task_kind, task_id))
        return True

    monkeypatch.setattr(lifecycle_module, "finalize_task_usage", _finalize)

    def _no_usage(*_args, **_kwargs):
        raise AssertionError("方案化分支不应产生任何用量")

    monkeypatch.setattr(usage_recorder_module, "_spawn", _no_usage)
    monkeypatch.setattr(usage_recorder_module, "_write_one", _no_usage)
    monkeypatch.setattr(usage_context_module, "set_usage_context", _no_usage)

    class _NoAgent:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("方案化分支不应构造旧流程的 agent")

    monkeypatch.setattr(tasks_module, "BlindCheckAgent", _NoAgent)
    return SimpleNamespace(db=db, published=published, finalized=finalized)


def _claimed(task):
    async def _claim(db, *, task_kind, task_id):
        assert task_kind == "blind_check" and task_id == task.id
        return task

    return _claim


@pytest.mark.parametrize("channel", [CHANNEL_WEB, CHANNEL_PLUGIN])
async def test_scheme_tasks_run_the_engine_with_the_callers_session(celery_env, monkeypatch, channel):
    """方案化任务认领后调服务端引擎：传同一个会话与取消事件，引擎的事件原样发出，完成后通知页面。"""
    task = SimpleNamespace(
        id="task-1", channel=channel, status="running", error_message=None, completed_at=None
    )
    monkeypatch.setattr(lifecycle_module, "claim_task_for_execution", _claimed(task))
    calls: list = []

    async def _engine(received_task, db, *, cancel_event, publish):
        calls.append((received_task, db, cancel_event))
        publish("status", {"status": "running", "phase": "engine_started"})
        return {"status": "completed", "summary": {"total_violations": 0}, "violation_count": 0}

    monkeypatch.setattr(engine_module, "run_scheme_check", _engine)

    result = await tasks_module._run_blind_check("task-1")

    assert result == {"status": "completed", "summary": {"total_violations": 0}, "violation_count": 0}
    assert len(calls) == 1 and calls[0][0] is task and calls[0][1] is celery_env.db
    assert calls[0][2] is not None  # 取消事件：引擎逐项之间看它
    assert celery_env.published == [
        ("task-1", "status", {"status": "running", "phase": "engine_started"}),
        ("task-1", "result", {"status": "completed", "summary": {"total_violations": 0}, "violation_count": 0}),
        ("task-1", "status", {"status": "completed"}),
    ]
    # 照常收尾：固化用量 → 结算（零用量，见下面的结算测试）
    assert celery_env.finalized == [("blind_check", "task-1")]


@pytest.mark.parametrize("channel", [CHANNEL_PLUGIN_LEGACY, None], ids=["explicit-legacy", "no-channel-attribute"])
async def test_legacy_tasks_still_take_the_plugin_flow(celery_env, monkeypatch, channel):
    """旧流程不变：认领后照旧先查工具会话；会话不存在仍是原来那句错误，不是「引擎尚未接入」。"""
    values = {
        "id": "task-legacy",
        "status": "running",
        "tool_session_id": "session-1",
        "error_message": None,
        "completed_at": None,
    }
    if channel is not None:
        values["channel"] = channel
    task = SimpleNamespace(**values)
    monkeypatch.setattr(lifecycle_module, "claim_task_for_execution", _claimed(task))

    class _LegacyDb(_ChannelDb):
        """旧流程的第一条查询是工具会话（按调用顺序作答）。"""

        def __init__(self):
            super().__init__()
            self.queries = []

        async def execute(self, statement):
            self.queries.append(str(statement).lower())
            if "vsto_tool_sessions" in self.queries[-1]:
                return _Result(None)  # 会话不存在
            raise AssertionError(f"旧流程不应走到这里: {self.queries[-1][:160]}")

    db = _LegacyDb()
    engine = SimpleNamespace(dispose=_async_value(None))
    monkeypatch.setattr(tasks_module, "_new_session_factory", lambda: (_DbFactory(db), engine))

    result = await tasks_module._run_blind_check("task-legacy")

    assert result == {"status": "error", "message": "VSTO 工具会话不存在"}
    assert len(db.queries) == 1 and task.status == "failed"
    assert task.error_message == "VSTO 工具会话不存在"
    assert celery_env.published == [] and celery_env.finalized == [("blind_check", "task-legacy")]


def test_task_channel_falls_back_to_legacy():
    assert _task_channel(SimpleNamespace(channel=CHANNEL_WEB)) == CHANNEL_WEB
    assert _task_channel(SimpleNamespace(channel=CHANNEL_PLUGIN_LEGACY)) == CHANNEL_PLUGIN_LEGACY
    # 迁移 054 之前的行 / 测试替身：读不到来源按旧流程对待（与列的默认值一致）
    assert _task_channel(SimpleNamespace()) == CHANNEL_PLUGIN_LEGACY
    assert _task_channel(SimpleNamespace(channel=None)) == CHANNEL_PLUGIN_LEGACY


# ---------------------------------------------------------------------------
# 6. 不计费的依据：零用量的 failed 任务结算出零点数
# ---------------------------------------------------------------------------


def _billable_row(**overrides):
    values = {
        "id": "task-1",
        "user_id": USER_ID,
        "channel": CHANNEL_WEB,
        "status": "failed",
        "cancel_reason": None,
        "billing_status": "pending",
        "billing_attempts": 0,
        "billing_error": None,
        "billing_settled_at": None,
        "billing_multiplier": Decimal("4"),
        "ocr_billing_multiplier": Decimal("2"),
        "usage_finalized_at": utc_now(),
        "document_name": "投标文件.docx",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class _SettlementDb:
    """settle_task_consumption 用到的查询，按表作答；任务名下没有用量流水。"""

    def __init__(self, task):
        self.task = task
        self.added = []
        self.commits = 0

    def add(self, value):
        self.added.append(value)

    async def flush(self):
        pass

    async def commit(self):
        self.commits += 1

    async def execute(self, statement):
        text = str(statement).lower()
        if "blind_check_tasks" in text:
            return _Result(self.task)
        if "consumption_records" in text:
            return _Result(None)  # 尚无结算行
        if "ai_usage_records" in text:
            return _Result(Decimal("0"))  # 成本合计 = 0：没有任何用量
        if "user_wallets" in text:
            return _Result(
                SimpleNamespace(
                    user_id=USER_ID,
                    balance_wen=100,
                    points=0,
                    recharge_balance_points=Decimal("100"),
                    gift_balance_points=Decimal("0"),
                )
            )
        if "from users" in text:
            return _Result(SimpleNamespace(username="tester"))
        raise AssertionError(f"_SettlementDb 没有为这条查询准备结果: {text[:160]}")


async def test_failed_scheme_task_settles_at_zero_charge(monkeypatch):
    """web 任务以 failed 结束后照常结算：成本取自用量流水，零用量 → 销售点数 0，钱包不动。"""
    db = _SettlementDb(_billable_row())
    allocate_calls: list = []

    async def _fake_allocate(_db, _wallet, **kwargs):
        allocate_calls.append(kwargs)
        return {
            "gift_used": Decimal("0"),
            "recharge_used": Decimal("0"),
            "earned_loyalty": 0,
            "before_recharge": Decimal("100"),
            "before_gift": Decimal("0"),
            "after_recharge": Decimal("100"),
            "after_gift": Decimal("0"),
            "folded_income": Decimal("0"),
            "weighted_unit_value": Decimal("0"),
        }

    monkeypatch.setattr(billing_module, "async_session_factory", _DbFactory(db))
    monkeypatch.setattr(billing_module, "allocate_consumption", _fake_allocate)
    monkeypatch.setattr(
        billing_module,
        "get_sales_config",
        _async_value(SimpleNamespace(sales_multiplier=Decimal("4"), ocr_multiplier=Decimal("2"))),
    )

    record = await billing_module.settle_task_consumption("blind_check", "task-1")

    assert record is not None
    assert record.cost_cny == Decimal("0") and record.cost_points == Decimal("0.000000")
    assert record.sales_points == Decimal("0") and record.consumed_wen == 0
    assert len(allocate_calls) == 1 and allocate_calls[0]["sales_points"] == Decimal("0")
    # 任务正常结算完毕：不滞留在 pending / retry，不占账号的并发名额
    assert db.task.billing_status == "settled"


def test_zero_cost_is_zero_points_for_any_multiplier():
    assert split_sales_points(Decimal("0"), Decimal("0"), Decimal("4"), Decimal("2")) == Decimal("0")
    assert split_sales_points(Decimal("0"), Decimal("0"), Decimal("1.5"), None) == Decimal("0")


def test_failed_is_not_a_waiver_case_so_zero_charge_relies_on_zero_usage():
    """failed 不在减免范围（只有非用户原因的 cancelled 才减免）：不扣积分靠的是这个分支不产生用量。
    任务 07 接入引擎后，引擎侧的系统原因失败仍须保证不留下用量，否则会按用量计费。"""
    assert waived_cancel_reason(_billable_row(status="failed")) is None
    assert waived_cancel_reason(_billable_row(status="cancelled", cancel_reason="snapshot_stale")) == "snapshot_stale"
