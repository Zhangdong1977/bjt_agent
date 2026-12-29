"""上传文件头判型的纯单测（2026-11-28 复盘 §6.3：假 .docx）。

纯单测：不连库、不连 Redis、不 import backend.main。只测 api/documents.py 里的同步纯函数
与校验函数——用一个内存 BytesIO 伪装 UploadFile。留痕（_record_rejected_upload）用假 session。
"""

import io
from pathlib import Path

import pytest
from fastapi import HTTPException, UploadFile

from backend.api import documents as documents_api
from backend.api.documents import (
    FILE_FORMAT_MISMATCH,
    REJECTED_UPLOAD_PARSE_ERROR_PREFIX,
    UploadFileFormatMismatch,
    _count_uploads_toward_limit,
    _detect_magic_kind,
    _record_rejected_upload,
    _validate_upload_file,
    _validate_upload_magic,
)

OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # Office 97-2003（.doc/.xls/.ppt）
ZIP_MAGIC = b"PK\x03\x04"  # OOXML / zip
PDF_MAGIC = b"%PDF-1.7\n%"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPG_MAGIC = b"\xff\xd8\xff\xe0"
RTF_MAGIC = b"{\\rtf1\\ansi"
HTML_MAGIC = b"<!DOCTYPE html><html>"


def _upload(filename: str, head: bytes, tail: bytes = b"\x00" * 64) -> UploadFile:
    """构造一个 UploadFile：内容 = head + tail，扩展名取自 filename。"""
    return UploadFile(filename=filename, file=io.BytesIO(head + tail))


# ---------------------------------------------------------------------------
# 判型的纯函数
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "head, expected",
    [
        (OLE_MAGIC, "旧版 .doc/.xls 等 Office 97-2003 文件"),
        (ZIP_MAGIC, "zip 压缩包"),
        (PDF_MAGIC, "PDF 文件"),
        (RTF_MAGIC, "RTF 文档"),
        (HTML_MAGIC, "HTML 网页文件"),
        (b"\x00\x01garbage", None),
        (b"", None),
    ],
)
def test_detect_magic_kind(head, expected):
    assert _detect_magic_kind(head) == expected


# ---------------------------------------------------------------------------
# 合法文件必须通过（不能误拒——这会让所有正常上传失败）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "filename, head",
    [
        ("投标文件.docx", ZIP_MAGIC),
        ("tender.docx", ZIP_MAGIC),
        ("报价表.xlsx", ZIP_MAGIC),
        ("招标文件.pdf", PDF_MAGIC),
        ("scan.PDF", PDF_MAGIC),  # 扩展名大小写不敏感
    ],
)
def test_valid_documents_pass_full_validation(filename, head):
    """审查/查重文档：走完整校验（默认白名单 pdf/docx/xlsx）。"""
    upload = _upload(filename, head)
    documents_api._validate_upload_file(upload)  # 不抛即通过


@pytest.mark.parametrize(
    "filename, head",
    [
        ("素材.md", b"# \xe6\xa0\x87\xe9\xa2\x98"),
        ("notes.markdown", b"plain text"),
        ("图.png", PNG_MAGIC),
        ("照片.jpg", JPG_MAGIC),
        ("照片.jpeg", JPG_MAGIC),
        ("cam.bmp", b"BM\x00\x00"),
        ("a.webp", b"RIFF\x00\x00\x00\x00WEBP"),
    ],
)
def test_valid_material_files_pass_magic_check(filename, head):
    """向导素材放开的图片/Markdown：判型必须放行（扩展名白名单由调用方传，不在此测）。"""
    upload = _upload(filename, head)
    ext = filename.rsplit(".", 1)[1].lower()
    _validate_upload_magic(upload, ext)  # 不抛即通过


def test_valid_docx_ole_tail_inside_zip_is_fine():
    """docx 内部可以嵌 OLE 对象（嵌入的 xls）——只看首部，不能被内部的 OLE 头误伤。"""
    upload = _upload("with_embedded.docx", ZIP_MAGIC + OLE_MAGIC)
    documents_api._validate_upload_file(upload)


# ---------------------------------------------------------------------------
# 伪装的旧版 .doc 必须被拒，且文案可读、错误码正确
# ---------------------------------------------------------------------------


def test_ole_disguised_as_docx_is_rejected_with_readable_message():
    upload = _upload("投标文件.docx", OLE_MAGIC)
    with pytest.raises(UploadFileFormatMismatch) as exc_info:
        documents_api._validate_upload_file(upload)
    assert exc_info.value.status_code == 400
    # detail 是字符串：前端 XHR 上传把 detail 原样当文案显示，不能是对象
    assert isinstance(exc_info.value.detail, str)
    assert "旧版 .doc" in exc_info.value.detail
    assert "另存为 .docx" in exc_info.value.detail
    assert exc_info.value.code == FILE_FORMAT_MISMATCH


def test_ole_disguised_as_xlsx_mentions_xls_and_xlsx():
    upload = _upload("报价.xlsx", OLE_MAGIC)
    with pytest.raises(UploadFileFormatMismatch) as exc_info:
        documents_api._validate_upload_file(upload)
    assert "旧版 .xls" in exc_info.value.detail
    assert "另存为 .xlsx" in exc_info.value.detail


def test_ole_disguised_as_pdf_does_not_claim_it_is_a_legacy_doc():
    """OLE 首部 + .pdf 扩展名：说明首部像旧版 Office，但不能说"另存为 .docx"（声明的是 pdf）。"""
    upload = _upload("招标文件.pdf", OLE_MAGIC)
    with pytest.raises(UploadFileFormatMismatch) as exc_info:
        documents_api._validate_upload_file(upload)
    detail = exc_info.value.detail
    assert "与扩展名 .pdf 不符" in detail
    assert "Office 97-2003" in detail
    assert "重新导出为 .pdf" in detail
    assert "另存为 .docx" not in detail


def test_rtf_disguised_as_docx_is_rejected_and_does_not_blame_legacy_doc():
    """文案不能撒谎：RTF 不是旧版 .doc，不能让用户照着"另存为 .docx"白忙。"""
    upload = _upload("memo.docx", RTF_MAGIC)
    with pytest.raises(UploadFileFormatMismatch) as exc_info:
        documents_api._validate_upload_file(upload)
    detail = exc_info.value.detail
    assert "RTF" in detail
    assert "旧版 .doc" not in detail


def test_html_disguised_as_docx_is_rejected():
    upload = _upload("export.docx", HTML_MAGIC)
    with pytest.raises(UploadFileFormatMismatch) as exc_info:
        documents_api._validate_upload_file(upload)
    assert "HTML" in exc_info.value.detail
    assert "旧版 .doc" not in exc_info.value.detail


def test_unrecognisable_content_hint_says_possibly_damaged():
    """下载不完整/损坏的 docx（首部不是 zip）——不能说成旧版 .doc，应提示可能损坏。"""
    upload = _upload("broken.docx", b"\x00\x01\x02\x03not-a-zip")
    with pytest.raises(UploadFileFormatMismatch) as exc_info:
        documents_api._validate_upload_file(upload)
    detail = exc_info.value.detail
    assert "与扩展名 .docx 不符" in detail
    assert "损坏或不完整" in detail
    assert "旧版 .doc" not in detail


def test_mismatch_is_a_http_exception_so_existing_handlers_return_400():
    upload = _upload("x.docx", OLE_MAGIC)
    with pytest.raises(HTTPException) as exc_info:
        documents_api._validate_upload_file(upload)
    assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# 读头后必须复位流位置——否则落盘文件会被截掉头部
# ---------------------------------------------------------------------------


def test_magic_check_rewinds_stream_for_valid_file():
    upload = _upload("ok.docx", ZIP_MAGIC)
    _validate_upload_magic(upload, "docx")
    assert upload.file.tell() == 0


def test_magic_check_rewinds_stream_even_when_rejecting():
    upload = _upload("bad.docx", OLE_MAGIC)
    with pytest.raises(UploadFileFormatMismatch):
        _validate_upload_magic(upload, "docx")
    assert upload.file.tell() == 0


def test_full_validation_leaves_stream_ready_for_save():
    """完整校验后流位置回到 0，剩余可读内容 = 整个文件（落盘不丢字节）。"""
    payload = ZIP_MAGIC + b"content-bytes" * 50
    upload = _upload("ok.docx", payload, tail=b"")  # tail 传空，文件内容恰为 payload
    documents_api._validate_upload_file(upload)
    assert upload.file.tell() == 0
    assert upload.file.read() == payload


def test_unreadable_stream_does_not_block_upload(monkeypatch):
    """判型是提示性的：读不了头就放行，交给解析器兜底。"""

    class Broken(io.BytesIO):
        def read(self, *args):
            raise OSError("stream broken")

    upload = UploadFile(filename="ok.docx", file=Broken(ZIP_MAGIC))
    # 不抛即通过
    _validate_upload_magic(upload, "docx")


def test_extension_without_signature_is_skipped():
    """没有登记签名的扩展名（md/markdown）不判型。"""
    upload = _upload("x.md", b"anything at all")
    _validate_upload_magic(upload, "md")


# ---------------------------------------------------------------------------
# 留痕：上传被拒时 documents 表留一行 status='failed'
# ---------------------------------------------------------------------------


class _FakeDb:
    def __init__(self, fail: bool = False):
        self.added = []
        self.commits = 0
        self.rollbacks = 0
        self.fail = fail

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        if self.fail:
            raise RuntimeError("db down")
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


@pytest.mark.asyncio
async def test_record_rejected_upload_persists_failed_row():
    db = _FakeDb()
    await _record_rejected_upload(
        db,
        project_id=None,
        owner_user_id="user-1",
        doc_type="tender",
        original_filename="投标文件.docx",
        detail="文件实为旧版 .doc（Word 97-2003），请用 Word 打开后另存为 .docx 再上传",
    )
    assert db.commits == 1 and db.rollbacks == 0
    assert len(db.added) == 1
    row = db.added[0]
    assert row.status == "failed"
    assert row.project_id is None
    assert row.owner_user_id == "user-1"
    assert row.doc_type == "tender"
    assert row.original_filename == "投标文件.docx"
    assert row.parse_error == (
        REJECTED_UPLOAD_PARSE_ERROR_PREFIX
        + "文件实为旧版 .doc（Word 97-2003），请用 Word 打开后另存为 .docx 再上传"
    )
    # 文件没有落盘：file_path 是标记值而不是真实路径
    assert row.file_path == documents_api._REJECTED_UPLOAD_FILE_PATH
    assert not Path(row.file_path).exists()


@pytest.mark.asyncio
async def test_record_rejected_upload_never_raises_when_db_fails():
    """留痕失败不能影响给用户的 400 响应。"""
    db = _FakeDb(fail=True)
    await _record_rejected_upload(
        db, project_id=None, owner_user_id="u", doc_type="bid",
        original_filename="x.docx", detail="d",
    )
    assert db.commits == 0 and db.rollbacks == 1


@pytest.mark.asyncio
async def test_record_rejected_upload_truncates_long_detail():
    db = _FakeDb()
    await _record_rejected_upload(
        db, project_id=None, owner_user_id="u", doc_type="bid",
        original_filename="n" * 400, detail="d" * 5000,
    )
    row = db.added[0]
    assert len(row.original_filename) <= 255
    assert len(row.parse_error) <= 4000


# ---------------------------------------------------------------------------
# 配额：failed 行不占配额（否则一个坏文件会把查重 A/B 侧名额永久占住）
# ---------------------------------------------------------------------------


class _FakeResult:
    def __init__(self, ids):
        self._ids = ids

    def scalars(self):
        return self

    def all(self):
        return list(self._ids)


class _CapturingDb:
    """记录 select 编译出的 WHERE 条件，验证计数确实排除了 status='failed'。"""

    def __init__(self, ids=("doc-1", "doc-2")):
        self.statements = []
        self._ids = ids

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _FakeResult(self._ids)


def _where_sql(stmt) -> str:
    # 编译后的语句形如 "SELECT documents.id \nFROM documents \nWHERE ..."；取 WHERE 之后的部分
    compiled = stmt.compile(compile_kwargs={"literal_binds": True})
    sql = str(compiled)
    assert "WHERE" in sql, sql
    return sql.split("WHERE", 1)[1].replace("\n", " ")


@pytest.mark.asyncio
async def test_limit_count_excludes_failed_rows():
    db = _CapturingDb()
    count = await _count_uploads_toward_limit(
        db, owner_user_id="u1", project_id=None, doc_type="duplicate_left", source="web"
    )
    assert count == 2
    where = _where_sql(db.statements[0])
    assert "status != 'failed'" in where
    assert "owner_user_id = 'u1'" in where
    assert "doc_type = 'duplicate_left'" in where


@pytest.mark.asyncio
async def test_limit_count_for_project_scope_excludes_failed_rows():
    db = _CapturingDb(ids=("only-one",))
    count = await _count_uploads_toward_limit(db, project_id="proj-1", doc_type="tender")
    assert count == 1
    where = _where_sql(db.statements[0])
    assert "status != 'failed'" in where and "project_id = 'proj-1'" in where
