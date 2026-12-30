"""解析接口限频在接口上的表现（任务 36）：429 + Retry-After + 文案，被限的请求不调模型、不落临时目录，
在限频之前就被拒的请求与未登录请求不计数，validate / catalog 不限频，Redis 不可用照常解析。

假 Redis + 可拨的时钟在 blind_check_parse_limit_fixtures.Harness；模型调用与上传解析管线换成会记数的桩。
"""

from __future__ import annotations

import json
import logging
import tempfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response

from backend.api import blind_check_scheme as route
from backend.api import deps
from backend.schemas.blind_check_scheme import SchemeDocumentInfo, SchemeDocumentParseResponse
from backend.services import blind_check_parse_limiter as limiter
from backend.services import blind_check_scheme_doc
from backend.tests import blind_check_parse_limit_fixtures as fx
from backend.tests import blind_check_scheme_fixtures as scheme_fx

pytestmark = pytest.mark.unit

LOGGER = "backend.services.blind_check_parse_limiter"
PARSE_URL = "/api/blind-check/scheme/parse"
DOCUMENT_URL = "/api/blind-check/scheme/parse-document"
VALIDATE_URL = "/api/blind-check/scheme/validate"
CATALOG_URL = "/api/blind-check/scheme/catalog"
TXT = "暗标编制要求：正文采用宋体小四号字，行距固定值25磅。".encode("utf-8")
MINUTE, DAY = limiter.MINUTE, limiter.DAY


class Boom(AssertionError):
    """模型 / 上传解析管线被调到了。限频要拦的请求不该走到那里；真走到了，测试在这里炸出来。"""


class ModelStub:
    """假的模型调用（``call_parse_model``）：记下调用次数；``explode`` 为真时抛 Boom，否则返回一份合法输出。"""

    def __init__(self):
        self.calls = 0
        self.explode = False

    async def __call__(self, messages):
        self.calls += 1
        if self.explode:
            raise Boom("the model was called")
        return json.dumps(scheme_fx.model_output(), ensure_ascii=False)


class DocumentStub:
    """假的上传解析管线（``parse_requirement_document``）：同上；正常时返回一份没有定位到要求的响应。"""

    def __init__(self):
        self.calls = 0
        self.explode = False

    async def __call__(self, path, *, kind, filename, generate, catalog):
        self.calls += 1
        if self.explode:
            raise Boom("the document parse was entered")
        return SchemeDocumentParseResponse(
            requirement_text="", items=[], unparsed=[], notes=[],
            document=SchemeDocumentInfo(filename=filename, kind=kind, chars=0, located=False, regions=[]),
        )


def _no_database():
    """这两个解析接口不该要数据库会话；真要了就在这里炸出来。"""
    raise AssertionError("the endpoint asked for a database session")
    yield  # noqa: F401 — 让 FastAPI 把它当成带收尾的依赖（与真的 get_db_session 同形）


class Api:
    """挂在 /api 下的方案接口 + 可切换的假登录用户；桩、假 Redis、临时目录都挂在上面。"""

    def __init__(self, monkeypatch, tmp_path: Path):
        self.harness = fx.Harness(monkeypatch)
        self.model = ModelStub()
        self.document = DocumentStub()
        self.tmp = tmp_path
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        monkeypatch.setattr(route, "load_catalog", lambda: scheme_fx.synthetic_catalog())
        monkeypatch.setattr(route, "call_parse_model", self.model)
        monkeypatch.setattr(blind_check_scheme_doc, "parse_requirement_document", self.document)
        self.app = FastAPI()
        self.app.include_router(route.router, prefix="/api")
        self.app.dependency_overrides[deps.get_db_session] = _no_database

    def client(self, *, logged_in: bool = True, user_id: str = "user-1") -> TestClient:
        self.app.dependency_overrides.pop(deps.get_current_active_user, None)
        if logged_in:
            self.app.dependency_overrides[deps.get_current_active_user] = lambda: fx.user(user_id)
        return TestClient(self.app)

    def prefill(self, endpoint: str, user_id: str = "user-1", **counts: int) -> None:
        """把某个用户某个接口的窗口计数直接写到上限（省得为了测第 N+1 次先把前 N 次跑一遍）。"""
        self.harness.fake.now = self.harness.now
        for window_name, count in counts.items():
            self.harness.fake.values[self.harness.key(window_name, endpoint, user_id)] = count

    def leftovers(self) -> list[str]:
        """临时目录里有没有本接口落下的上传件。"""
        return sorted(path.name for path in self.tmp.glob("bjt-scheme-doc-*"))


@pytest.fixture
def api(monkeypatch, tmp_path) -> Api:
    return Api(monkeypatch, tmp_path)


def paste(client: TestClient) -> Response:
    return client.post(PARSE_URL, json={"requirement_text": scheme_fx.REQUIREMENT_TEXT})


def upload(client: TestClient, filename: str = "要求.txt", content: bytes = TXT) -> Response:
    return client.post(DOCUMENT_URL, files={"file": (filename, content, "text/plain")})


# ---------------------------------------------------------------------------
# 被限的请求：429 + Retry-After + 文案；不调模型、不落临时目录
# ---------------------------------------------------------------------------

def test_paste_parse_over_the_limit_is_429_with_retry_after_and_never_reaches_the_model(api):
    api.harness.settings.blind_check_scheme_parse_per_minute = 2
    api.prefill(limiter.PARSE, minute=2)
    api.model.explode = True

    response = paste(api.client())

    assert response.status_code == 429
    # 文案与 Retry-After 是同一个数：离这一分钟结束还差的秒数，向上取整（BASE_NOW 在整分钟里第 20 秒）
    assert response.headers["retry-after"] == "40"
    assert response.json() == {"detail": "操作过于频繁，请 40 秒后再试"}
    assert api.model.calls == 0
    assert api.harness.count(MINUTE) == 2  # 被拒的这一次没有占额度


def test_document_parse_over_the_limit_is_429_without_spooling_the_file_or_entering_the_parse(api):
    api.prefill(limiter.PARSE_DOCUMENT, minute=5)
    api.document.explode = True
    api.model.explode = True

    response = upload(api.client())

    assert response.status_code == 429
    assert (response.headers["retry-after"], response.json()) == ("40", {"detail": "操作过于频繁，请 40 秒后再试"})
    assert api.document.calls == 0 and api.model.calls == 0
    assert api.leftovers() == []  # 上传件没有落到临时目录


def test_reaching_the_daily_cap_reports_the_seconds_until_beijing_midnight(api):
    api.prefill(limiter.PARSE_DOCUMENT, day=50)

    response = upload(api.client())

    assert response.status_code == 429
    assert response.headers["retry-after"] == str(fx.SECONDS_UNTIL_BEIJING_MIDNIGHT)
    assert response.json() == {"detail": f"操作过于频繁，请 {fx.SECONDS_UNTIL_BEIJING_MIDNIGHT} 秒后再试"}


def test_the_limit_is_per_user(api):
    api.prefill(limiter.PARSE, user_id="user-1", minute=10)

    assert paste(api.client(user_id="user-1")).status_code == 429
    assert paste(api.client(user_id="user-2")).status_code == 200
    assert api.harness.count(MINUTE, limiter.PARSE, "user-2") == 1


# ---------------------------------------------------------------------------
# 不计数的请求：限频之前就被拒的、未登录的；不限频的接口
# ---------------------------------------------------------------------------

def test_requests_refused_before_the_limit_do_not_use_it_up(api, monkeypatch):
    monkeypatch.setattr(route, "SCHEME_DOC_MAX_BYTES", 1024 * 1024)  # 不必真的传 30 MB
    client = api.client()

    blank = client.post(PARSE_URL, json={"requirement_text": "  \n "})  # 422：还没到限频
    unsupported = upload(client, filename="要求.doc", content=b"\xd0\xcf\x11\xe0" + b"\x00" * 64)  # 415
    oversized = upload(client, content=b"x" * (1024 * 1024 + 1))  # 413

    assert (blank.status_code, unsupported.status_code, oversized.status_code) == (422, 415, 413)
    assert api.harness.fake.attempts == 0  # 一次都没去 Redis 计数
    assert api.model.calls == api.document.calls == 0


def test_unauthenticated_requests_are_refused_by_login_and_never_counted(api):
    client = api.client(logged_in=False)

    assert paste(client).status_code == 401
    assert upload(client).status_code == 401

    assert api.harness.fake.attempts == 0
    assert api.model.calls == api.document.calls == 0 and api.leftovers() == []


def test_validate_and_catalog_are_not_rate_limited(api):
    api.prefill(limiter.PARSE, minute=10)  # 两个解析接口都已经到上限
    api.prefill(limiter.PARSE_DOCUMENT, minute=5)
    client = api.client()

    for _ in range(15):
        assert client.post(VALIDATE_URL, json={"items": []}).status_code == 200
        assert client.get(CATALOG_URL).status_code == 200

    assert api.harness.fake.attempts == 0


# ---------------------------------------------------------------------------
# 放行的请求照常；Redis 不可用照常
# ---------------------------------------------------------------------------

def test_allowed_requests_reach_the_model_and_are_counted(api):
    client = api.client()

    parsed = paste(client)
    assert parsed.status_code == 200 and [item["label"] for item in parsed.json()["items"]] == [
        "页上边距", "页下边距", "正文字体", "正文字号", "行距", "不允许出现投标人名称"
    ]
    assert api.model.calls == 1
    assert (api.harness.count(MINUTE), api.harness.count(DAY)) == (1, 1)

    document = upload(client)
    assert document.status_code == 200 and document.json()["document"] == {
        "filename": "要求.txt", "kind": "txt", "pages": None, "paragraphs": None, "chars": 0, "likely_scanned": False,
        "pages_without_text": None, "text_box_paragraphs": None, "located": False, "regions": [], "truncated": False,
    }
    assert api.document.calls == 1 and api.leftovers() == []
    assert (api.harness.count(MINUTE, limiter.PARSE_DOCUMENT), api.harness.count(DAY, limiter.PARSE_DOCUMENT)) == (1, 1)


def test_a_redis_outage_does_not_stop_parsing(api, caplog):
    api.harness.fake.fail_with = ConnectionError("Error 111 connecting to 10.0.0.1:6379. Connection refused.")

    with caplog.at_level(logging.ERROR, logger=LOGGER):
        client = api.client()
        parsed, document = paste(client), upload(client)

    assert parsed.status_code == 200 and document.status_code == 200
    assert api.model.calls == 1 and api.document.calls == 1
    errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1 and "endpoint=parse user_id=user-1" in errors[0]  # 第二个请求在冷却期里，不再试也不再记
