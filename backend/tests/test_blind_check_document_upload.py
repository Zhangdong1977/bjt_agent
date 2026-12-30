"""暗标检查待检文档的上传与隔离（任务 06，doc/workspace/49-blind-check-web-scheme.md §4.6）。

``POST /api/documents/blind-check``：本期只收 docx，文件校验与草稿上传同一套；文档用独立的
类型 / 来源标记——只落盘、不触发 markdown 解析，不进标书检查页的草稿列表，也就不会被页面的
草稿自动清理（loadDraftDocuments 删掉已解析的遗留草稿）扫到。

纯单测：FastAPI TestClient + 覆盖依赖的假会话 / 假用户，工作目录指到 tmp_path，
解析任务换成一个哨兵（不 import 真的 document_parser，不连库、不碰 Celery）。
"""

from __future__ import annotations

import base64
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import deps
from backend.api import documents as documents_api
from backend.api.documents import (
    BLIND_CHECK_DOC_SOURCE,
    BLIND_CHECK_DOC_STATUS,
    BLIND_CHECK_DOC_TYPE,
    drafts_router,
    list_draft_documents,
)
from backend.utils.time_utils import utc_now

pytestmark = pytest.mark.unit

ZIP_MAGIC = b"PK\x03\x04"
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
# .docx 的 MIME 类型；接口不看它，只看文件名后缀与文件头
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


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

    def scalars(self):
        return _Rows(self.value) if isinstance(self.value, list) else self.value


class _FakeDb:
    """按调用顺序返回预设结果的假会话；flush 时给新增的 ORM 对象补 id（列默认值在 flush 时才生效）。"""

    def __init__(self, results=()):
        self.results = list(results)
        self.added = []
        self.commits = 0
        self.rollbacks = 0
        self.statements = []
        self.fail_flush = False

    async def execute(self, statement):
        self.statements.append(statement)
        return _Result(self.results.pop(0) if self.results else [])

    def add(self, value):
        self.added.append(value)

    async def flush(self):
        if self.fail_flush:
            raise RuntimeError("insert failed")
        for index, value in enumerate(self.added, start=1):
            if getattr(value, "id", None) is None and hasattr(value, "__tablename__"):
                # 列默认值在 flush 时才生效：补 id 与审计列（同真会话的行为）
                value.id = f"row-{index}"
                value.created_at = utc_now()

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def refresh(self, _value):
        pass


class _ParseSentinel:
    """顶替 backend.tasks.document_parser.parse_document：谁派发了解析就记下来。"""

    def __init__(self):
        self.dispatched = []

    def delay(self, document_id, *_args, **_kwargs):
        self.dispatched.append(document_id)


@pytest.fixture
def parse_sentinel(monkeypatch):
    sentinel = _ParseSentinel()
    fake_module = types.ModuleType("backend.tasks.document_parser")
    fake_module.parse_document = sentinel
    monkeypatch.setitem(sys.modules, "backend.tasks.document_parser", fake_module)
    return sentinel


@pytest.fixture
def workspace(monkeypatch, tmp_path):
    """documents 模块里的 settings 换成指向 tmp_path 的假配置（上传上限保持 1 MiB 量级，便于造超限文件）。"""
    fake_settings = SimpleNamespace(
        max_upload_size_bytes=1024 * 1024,
        max_upload_size_mb=1,
        workspace_path=tmp_path,
        upload_bytes_per_sec=0,
        review_doc_role_limit=5,
    )
    monkeypatch.setattr(documents_api, "settings", fake_settings)
    return tmp_path


def _client(db: _FakeDb, *, user_id: str = "user-1") -> TestClient:
    app = FastAPI()
    app.include_router(drafts_router, prefix="/api")
    app.dependency_overrides[deps.get_db_session] = lambda: db
    app.dependency_overrides[deps.get_current_active_user] = lambda: SimpleNamespace(id=user_id)
    return TestClient(app)


def _upload(client: TestClient, filename: str, content: bytes = ZIP_MAGIC + b"\x00" * 64):
    return client.post("/api/documents/blind-check", files={"file": (filename, content, DOCX_MIME)})


def _where_sql(statement) -> str:
    compiled = statement.compile(compile_kwargs={"literal_binds": True})
    sql = str(compiled)
    assert "WHERE" in sql, sql
    return " ".join(sql.split("WHERE", 1)[1].split())


# ---------------------------------------------------------------------------
# 上传成功：只落盘、不解析
# ---------------------------------------------------------------------------


def test_blind_check_upload_saves_docx_and_never_dispatches_parsing(workspace, parse_sentinel):
    db = _FakeDb()
    payload = ZIP_MAGIC + b"word-document-bytes"

    response = _upload(_client(db), "投标文件.docx", payload)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["doc_type"] == BLIND_CHECK_DOC_TYPE
    assert body["status"] == BLIND_CHECK_DOC_STATUS
    assert body["original_filename"] == "投标文件.docx"
    assert body["project_id"] is None and body["owner_user_id"] == "user-1"
    # 不走解析：没有解析产物
    assert body["parsed_markdown_path"] is None and body["parsed_html_path"] is None

    assert len(db.added) == 1
    document = db.added[0]
    # 独立的来源标记：不是草稿的 "web"
    assert document.source == BLIND_CHECK_DOC_SOURCE
    assert document.doc_type == BLIND_CHECK_DOC_TYPE and document.status == BLIND_CHECK_DOC_STATUS
    assert db.commits == 1 and db.rollbacks == 0

    # 文件原样落在 workspace/{user_id}/_blind_check/ 下（与草稿目录 _drafts 分开）
    saved = Path(document.file_path)
    assert saved.read_bytes() == payload
    assert saved.parent == workspace / "user-1" / "_blind_check"
    assert not (workspace / "user-1" / "_drafts").exists()

    assert parse_sentinel.dispatched == []


def test_regular_draft_upload_still_dispatches_parsing(workspace, parse_sentinel):
    """对照：同一套假件下，标书检查页的草稿上传照旧派发解析——上面那条「不解析」不是因为哨兵没接上。"""
    db = _FakeDb()
    client = _client(db)

    response = client.post(
        "/api/documents/upload",
        params={"doc_type": "tender"},
        files={"file": ("招标文件.pdf", b"%PDF-1.7" + b"\x00" * 16, "application/pdf")},
    )

    assert response.status_code == 201, response.text
    assert parse_sentinel.dispatched == [db.added[0].id]


# ---------------------------------------------------------------------------
# 上传拒绝：扩展名、文件头、大小、空文件、文件名
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "content", "fragment"),
    [
        ("投标文件.pdf", b"%PDF-1.7" + b"\x00" * 16, "暂不支持 pdf 格式，请上传 DOCX 文件"),
        ("投标文件.docx.txt", b"plain text", "暂不支持 txt 格式，请上传 DOCX 文件"),
    ],
)
def test_upload_rejects_extensions_other_than_docx(workspace, filename, content, fragment):
    db = _FakeDb()

    response = _upload(_client(db), filename, content)

    assert response.status_code == 400
    assert fragment in response.json()["detail"]
    assert db.added == []  # 扩展名不符不留痕、不落盘
    assert not (workspace / "user-1").exists()


def test_upload_rejects_legacy_doc_with_a_save_as_hint(workspace):
    """.doc（OLE 头）：本期只收 docx，提示另存为 .docx。"""
    db = _FakeDb()

    response = _upload(_client(db), "旧版.doc", OLE_MAGIC + b"\x00" * 64)

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "暂不支持 doc 格式" in detail and "另存为 .docx" in detail
    assert db.added == []


@pytest.mark.parametrize(
    ("head", "fragment"),
    [
        (OLE_MAGIC, "文件实为旧版 .doc（Word 97-2003），请用 Word 打开后另存为 .docx 再上传"),
        (b"{\\rtf1", "文件内容与扩展名 .docx 不符"),
    ],
)
def test_upload_rejects_magic_mismatch_and_keeps_a_trace_row(workspace, head, fragment):
    """扩展名是 .docx、文件头不是：拒绝落盘，并在 documents 表留一行 failed 的留痕（带暗标来源）。"""
    db = _FakeDb()

    response = _upload(_client(db), "假货.docx", head + b"\x00" * 64)

    assert response.status_code == 400
    assert fragment in response.json()["detail"]
    assert not (workspace / "user-1").exists()
    assert len(db.added) == 1
    trace = db.added[0]
    assert trace.status == "failed"
    assert trace.doc_type == BLIND_CHECK_DOC_TYPE and trace.source == BLIND_CHECK_DOC_SOURCE
    assert trace.file_path == documents_api._REJECTED_UPLOAD_FILE_PATH
    assert trace.parse_error.startswith(documents_api.REJECTED_UPLOAD_PARSE_ERROR_PREFIX)
    assert db.commits == 1


def test_upload_rejects_oversize_file(workspace, monkeypatch):
    monkeypatch.setattr(documents_api.settings, "max_upload_size_bytes", 64)
    monkeypatch.setattr(documents_api.settings, "max_upload_size_mb", 1)
    db = _FakeDb()

    response = _upload(_client(db), "大文件.docx", ZIP_MAGIC + b"\x00" * 200)

    assert response.status_code == 413
    assert "文件过大" in response.json()["detail"]
    assert db.added == [] and not (workspace / "user-1").exists()


@pytest.mark.parametrize(
    ("filename", "content", "fragment"),
    [
        ("空.docx", b"", "文件内容为空"),
        ("bad?name.docx", ZIP_MAGIC, "文件名包含系统不支持的特殊字符"),
        ("CON.docx", ZIP_MAGIC, "文件名包含系统不支持的特殊字符"),
        ("trailing..docx", ZIP_MAGIC, "文件名包含系统不支持的特殊字符"),
    ],
)
def test_upload_rejects_empty_file_and_unstorable_names(workspace, filename, content, fragment):
    db = _FakeDb()

    response = _upload(_client(db), filename, content)

    assert response.status_code == 400
    assert fragment in response.json()["detail"], response.text
    assert db.added == [] and not (workspace / "user-1").exists()


def test_upload_requires_authentication():
    """没有登录态时 401：路由的当前用户依赖没有被绕开。"""
    app = FastAPI()
    app.include_router(drafts_router, prefix="/api")
    client = TestClient(app)

    response = _upload(client, "投标文件.docx")

    assert response.status_code == 401


def test_failed_insert_removes_the_saved_file(workspace):
    """行没进库就不留孤儿文件：flush 失败 → 回滚并删掉刚落盘的文件。"""
    db = _FakeDb()
    db.fail_flush = True

    with pytest.raises(RuntimeError, match="insert failed"):
        _upload(_client(db), "投标文件.docx")

    assert db.rollbacks == 1 and db.commits == 0
    blind_dir = workspace / "user-1" / "_blind_check"
    assert not blind_dir.exists() or list(blind_dir.iterdir()) == []


def test_rfc2047_filename_from_dotnet_client_is_decoded(workspace):
    """插件端（.NET HttpClient）上传的中文名是 encoded-word（整个文件名编成一个）：还原成原名再校验、落盘。"""
    db = _FakeDb()
    encoded_word = "=?utf-8?B?" + base64.b64encode("投标文件.docx".encode("utf-8")).decode("ascii") + "?="
    assert encoded_word.endswith("?=") and Path(encoded_word).suffix == ""  # 不解码就没有扩展名

    response = _upload(_client(db), encoded_word)

    assert response.status_code == 201, response.text
    assert response.json()["original_filename"] == "投标文件.docx"
    assert Path(db.added[0].file_path).name.startswith("投标文件_")


# ---------------------------------------------------------------------------
# 隔离：不进草稿列表、进不了草稿流程
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_drafts_listing_excludes_blind_check_documents():
    """草稿列表是页面自动清理的数据源：查询必须同时限定草稿来源并排除暗标类型。"""
    db = _FakeDb()
    user = SimpleNamespace(id="user-1")

    await list_draft_documents(db, user)

    where = _where_sql(db.statements[0])
    assert "documents.owner_user_id = 'user-1'" in where
    assert "documents.project_id IS NULL" in where
    assert "documents.source = 'web'" in where
    assert f"documents.doc_type != '{BLIND_CHECK_DOC_TYPE}'" in where


def test_blind_check_type_is_rejected_by_the_draft_upload(workspace, parse_sentinel):
    """暗标类型不在草稿的类型白名单里：走草稿接口上传不收，也就不会被当成草稿解析、清理。"""
    db = _FakeDb()

    response = _client(db).post(
        "/api/documents/upload",
        params={"doc_type": BLIND_CHECK_DOC_TYPE},
        files={"file": ("投标文件.docx", ZIP_MAGIC + b"\x00" * 8, DOCX_MIME)},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "文档类型不正确"
    assert db.added == [] and parse_sentinel.dispatched == []


def test_blind_check_document_cannot_be_attached_to_a_project(workspace):
    """attach 只认当前用户的 web 草稿：暗标上传件（来源标记不同）关联不到项目。"""
    project = SimpleNamespace(
        id="project-1", user_id="user-1", is_deleted=False, project_type="review", duplicate_mode="pair"
    )
    blind_document = SimpleNamespace(
        id="doc-blind", owner_user_id="user-1", project_id=None, source=BLIND_CHECK_DOC_SOURCE,
        doc_type=BLIND_CHECK_DOC_TYPE, status=BLIND_CHECK_DOC_STATUS,
    )
    db = _FakeDb(results=[project, blind_document])

    response = _client(db).post("/api/documents/doc-blind/attach", params={"project_id": "project-1"})

    assert response.status_code == 400
    assert "不可关联" in response.json()["detail"]
    assert blind_document.project_id is None and db.commits == 0


def test_document_constants_are_separate_from_review_drafts():
    """类型与来源都不得落进草稿的白名单 / 既有取值：一旦相同，隔离就失效。"""
    assert BLIND_CHECK_DOC_TYPE not in documents_api.ALL_DOC_TYPES
    assert BLIND_CHECK_DOC_SOURCE != "web" and BLIND_CHECK_DOC_SOURCE != "api"
    assert BLIND_CHECK_DOC_STATUS not in {"pending", "parsing", "parsed", "failed"}
    assert documents_api.BLIND_CHECK_EXTENSIONS == {"docx"}


@pytest.mark.asyncio
async def test_draft_deletion_endpoint_refuses_blind_check_uploads(tmp_path):
    """暗标待检文档不能经 DELETE /documents/drafts/{id} 删除（进行中的检查正在读它）：
    回 409、文件与行都不动；普通的草稿照常能删。"""
    from types import SimpleNamespace

    from fastapi import HTTPException

    document = SimpleNamespace(
        id="d1", owner_user_id="user-1", project_id=None,
        doc_type=documents_api.BLIND_CHECK_DOC_TYPE, source=documents_api.BLIND_CHECK_DOC_SOURCE,
        file_path=str(tmp_path / "blind.docx"),
    )
    Path(document.file_path).write_bytes(b"x")

    class _Db:
        def __init__(self, target):
            self.target = target
            self.deleted = []

        async def execute(self, _statement):
            return SimpleNamespace(scalar_one_or_none=lambda: self.target)

        async def delete(self, row):
            self.deleted.append(row)

    db = _Db(document)
    with pytest.raises(HTTPException) as excinfo:
        await documents_api.delete_draft_document("d1", db, SimpleNamespace(id="user-1"))

    assert excinfo.value.status_code == 409 and "不能在这里删除" in excinfo.value.detail
    assert db.deleted == [] and Path(document.file_path).exists()

    plain = SimpleNamespace(id="d2", owner_user_id="user-1", project_id=None, doc_type="review_doc", source="web",
                           file_path=str(tmp_path / "draft.docx"))
    Path(plain.file_path).write_bytes(b"y")
    db = _Db(plain)
    await documents_api.delete_draft_document("d2", db, SimpleNamespace(id="user-1"))

    assert db.deleted == [plain] and not Path(plain.file_path).exists()
