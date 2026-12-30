"""归档下线工具对暗标上传件 / 批注件的处理（任务 25，scripts/archive_bids.py）。

全部在 pytest 临时目录里用构造数据跑：workspace、暂存区、数据库都是临时的（``tests/archive_bids_fake_db.py``），
不连任何库、不碰真实 workspace。调用的是工具里选择 / 收集 / 打包 / 验证 / 删除这几个函数本身，不通过命令行启动工具
（命令行入口只验证参数怎么传：处理函数与所有对外动作都换成记录调用的桩，整个文件在断网的夹具下运行）。

- 默认范围（不传 ``--include-blind-check``）：暗标上传件不被选成孤儿文档单元，``_blind_check/`` 不被清扫，
  其它文件的处理与从前一样；
- 开启后：到期（最后一次活动起 7 天）且任务全部终态、计费已结算的上传件连同批注件才入选；
  进行中、未结算、未到期的都不入选；没有任务关联的上传件同样 7 天后入选；
- 删除沿用三重门（本地解密验证 → 暂存包校验 → 删除前逐单元复查）；删文件不删库：任务与报告保留，
  ``document_id`` 与批注件两列保持原值（与审查对 documents 的口径一致）；
- 暗标单元的路径围栏：只收集落在本用户 ``_blind_check/`` 里的文件；
- 文件删除后：批注文档接口回 410，报告接口照常返回。
"""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from backend.api import blind_check_annotate as annotate_api
from backend.api import deps
from backend.api.blind_check import router as blind_check_router
from backend.models import BlindCheckItemResult, BlindCheckTask, BlindCheckViolation, Document
from backend.models.blind_check_task import CHANNEL_WEB
from backend.scripts import archive_bids as archive
from backend.tests import archive_bids_fake_db as fake
from backend.tests import blind_check_engine_db as engine_db
from backend.tests.test_blind_check_annotate import make_docx

pytestmark = pytest.mark.unit

USER, OTHER = "user-1", "user-2"
DAYS = 7


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """这个文件里的测试一律不许联网：归档工具真跑起来会经 SSH 连节点，这里从插座上拔掉。
    只放行 Windows 上 asyncio 给事件循环自用的一对本机回环套接字（127.0.0.1 / ::1）。"""
    real_connect = socket.socket.connect

    def connect(sock, address):
        if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
            return real_connect(sock, address)
        raise AssertionError("归档下线工具的单测不允许建立任何网络连接：%r" % (address,))

    monkeypatch.setattr(socket.socket, "connect", connect)


@pytest.fixture
def sb(tmp_path, monkeypatch):
    """临时环境：workspace / 暂存区 / 数据库都在 tmp_path 下（见 archive_bids_fake_db.make_sandbox）。"""
    box = fake.make_sandbox(tmp_path, monkeypatch, archive)
    fake.install_fake_openssl(archive, monkeypatch)
    monkeypatch.setattr(archive, "find_openssl", lambda: "fake-openssl")
    yield box
    box.session.close()
    box.engine.dispose()


# ---------------------------------------------------------------------------
# 造数据
# ---------------------------------------------------------------------------


def add_document(box, doc_id, *, age_days=8, user=USER, status="ready", doc_type="blind_check", source="blind_check",
                 path=None, project_id=None, on_disk=True) -> Path:
    """一行 documents（默认：8 天前的暗标上传件）+ 磁盘上的文件。``path`` 给了就把文件放到那里、登记的路径也是它；
    ``on_disk=False`` 只写库不落盘（文件已被别的途径删掉的形态）。"""
    target = path or box.blind_dir(user) / (doc_id + ".docx")
    if on_disk:
        box.write(target, doc_id.encode())
    box.session.add(Document(
        id=doc_id, project_id=project_id, owner_user_id=user, source=source, doc_type=doc_type,
        original_filename=doc_id + ".docx", file_path=str(target), status=status, updated_at=fake.days_ago(age_days),
    ))
    box.session.commit()
    return target


def add_task(box, task_id, *, doc_id, age_days=8, status="completed", billing="settled", user=USER, annotated=True):
    """一个暗标检查任务；``annotated`` 为真时磁盘上有一份批注件（修改时间同样设到 ``age_days`` 天前）、
    任务行记着它的路径与生成时间。"""
    row = BlindCheckTask(
        id=task_id, user_id=user, requirement_text="", channel=CHANNEL_WEB, status=status, document_id=doc_id,
        billing_status=billing, summary={"total_violations": 1}, updated_at=fake.days_ago(age_days),
    )
    if annotated:
        target = box.annotated(user, task_id)
        box.write(target, task_id.encode(), age_days=age_days)
        row.annotated_file_path = str(target)
        row.annotated_generated_at = fake.days_ago(age_days)
    box.session.add(row)
    box.session.commit()
    return row


def add_report_rows(box, task_id):
    """一个不通过的检查项 + 一条违规记录（报告接口与批注接口读的就是这两张表）。"""
    box.session.add(BlindCheckItemResult(
        id="ir-" + task_id, task_id=task_id, group_key="body", item_key="font_names", group_label="正文", label="正文字体",
        raw="宋体", level="fatal", level_source="official", status="failed", violation_count=1, sort_order=1,
    ))
    box.session.flush()
    box.session.add(BlindCheckViolation(
        id="vr-" + task_id, task_id=task_id, item_result_id="ir-" + task_id, group_key="body", item_key="font_names",
        level="fatal", paragraph_index=1, char_start=0, char_end=2, story="main", section_index=0,
        location_label="第 1 段", actual_display="黑体", detail="要求宋体；本段有 2 个字不是",
    ))
    box.session.commit()


def units(ctx, include=False):
    """单元标签集合：``类型:键``。"""
    return {u["type"] + ":" + u["key"] for u in asyncio.run(archive.select_units(ctx, DAYS, include_blind_check=include))}


def files_of(ctx, unit_type, key, user=USER):
    return sorted(rp for rp, _rel, _h, _sz in asyncio.run(archive.collect_unit_files(
        ctx, {"type": unit_type, "key": key, "user_id": user}, with_hash=False)))


def blind_files(box):
    return sorted(str(p.relative_to(box.ws)) for p in box.blind_dir(USER).rglob("*") if p.is_file())


def run_batch(box, include):
    """节点侧打包 → 本地解密验证 → 节点侧删除，三个函数依次各跑一遍（不经过命令行与 SSH）。
    返回删除阶段写出的 purge_result.json。"""
    name = "batch-%s" % ("blind" if include else "default")
    archive.cmd_node_archive(SimpleNamespace(
        batch_id=name, retention_days=DAYS, max_bytes=None, include_blind_check=include))
    archive.verify_batch(box.staging / name, fake.PASSPHRASE)
    archive.cmd_node_purge(SimpleNamespace(batch_id=name))
    return json.loads((box.staging / name / "purge_result.json").read_text(encoding="utf-8"))


def every_file_the_tool_would_touch(ctx, include=False):
    """按当前数据跑一遍选择 + 收集（只读），返回工具会经手的所有文件路径。"""
    touched = set()
    for unit in asyncio.run(archive.select_units(ctx, DAYS, include_blind_check=include)):
        touched.update(rp for rp, _rel, _h, _sz in asyncio.run(archive.collect_unit_files(ctx, unit, with_hash=False)))
    return touched


# ---------------------------------------------------------------------------
# 默认范围：不传 --include-blind-check
# ---------------------------------------------------------------------------


class TestDefaultScope:
    def test_blind_uploads_are_not_orphan_docs_and_the_blind_dir_is_not_swept(self, sb):
        add_document(sb, "doc-old")                    # 8 天前上传、没有任务：从前会被当成孤儿文档
        add_task(sb, "task-old", doc_id="doc-old")     # 它的批注件（8 天前生成的）：不在 documents 表里，从前会被清扫清掉
        sb.write(sb.blind_dir(USER) / "no-row.docx", age_days=8)       # 行已不在的上传件：从前同样会被清扫清掉
        add_document(sb, "draft-old", doc_type="bid", source="web", status="parsed",
                     path=sb.path(USER, "_drafts", "old.pdf"))
        stale = sb.write(sb.path(USER, "_drafts", "stale.txt"), age_days=8)      # 没有任何 DB 行引用的旧草稿文件
        ctx = archive.NodeCtx()

        selected = units(ctx)
        touched = every_file_the_tool_would_touch(ctx)

        assert "blind_doc:doc-old" not in selected and "blind_annot:task-old" not in selected
        assert "orphan_doc:draft-old" in selected                      # 普通孤儿文档照旧
        assert not [tag for tag in selected if tag.startswith(("blind_doc:", "blind_annot:"))]
        assert stale in touched and sb.path(USER, "_drafts", "old.pdf") in touched
        assert not [p for p in touched if sb.blind_dir(USER).resolve() in p.parents], touched  # _blind_check 下的都不碰

    def test_default_batch_leaves_blind_files_alone_and_still_purges_other_expired_files(self, sb):
        blind_upload = add_document(sb, "doc-old")
        add_task(sb, "task-old", doc_id="doc-old")
        draft = add_document(sb, "draft-old", doc_type="bid", source="web", status="parsed",
                             path=sb.path(USER, "_drafts", "old.pdf"))
        stale = sb.write(sb.path(USER, "_drafts", "stale.txt"), age_days=8)

        result = run_batch(sb, include=False)

        manifest = json.loads((sb.staging / "batch-default" / "batch_manifest.json").read_text(encoding="utf-8"))
        assert manifest["include_blind_check"] is False
        assert {u["type"] for u in manifest["units"]} == {"orphan_doc", "sweep"}
        assert result["skipped"] == []
        assert not draft.exists() and not stale.exists()                 # 从前会清的照常清掉
        assert blind_upload.is_file() and sb.annotated(USER, "task-old").is_file()
        assert blind_files(sb) == sorted(str(p.relative_to(sb.ws)) for p in (blind_upload, sb.annotated(USER, "task-old")))


# ---------------------------------------------------------------------------
# 传了 --include-blind-check：哪些入选
# ---------------------------------------------------------------------------


BLIND_TAGS = ("blind_doc:", "blind_annot:")


class TestSelectionWithFlag:
    def test_only_expired_uploads_whose_tasks_are_all_terminal_and_settled_are_selected(self, sb):
        add_document(sb, "fresh-no-task", age_days=2)                                   # 还没到 7 天
        add_document(sb, "old-no-task")                                                 # 到期、没发起过检查
        add_document(sb, "old-done")
        add_task(sb, "t-done", doc_id="old-done")                                       # 到期、检查已结束
        add_document(sb, "running")
        add_task(sb, "t-running", doc_id="running", status="running")                   # 检查还在进行（哪怕已经很久）
        add_document(sb, "unsettled")
        add_task(sb, "t-unsettled", doc_id="unsettled", billing="retry")                # 计费还没结算
        add_document(sb, "old-upload-recent-task", age_days=30)
        add_task(sb, "t-recent", doc_id="old-upload-recent-task", age_days=2)           # 上传很久了，但 2 天前才检查完
        add_document(sb, "two-tasks", age_days=30)
        add_task(sb, "t-first", doc_id="two-tasks")
        add_task(sb, "t-second", doc_id="two-tasks", status="cancelled", age_days=3)    # 后一次检查 3 天前才取消
        add_document(sb, "rejected", status="failed", on_disk=False)                    # 上传被拒的留痕行（没有文件）
        add_document(sb, "someone-else", user=OTHER)                                    # 另一个用户的到期上传件

        selected = units(archive.NodeCtx(), include=True)

        assert {tag for tag in selected if tag.startswith(BLIND_TAGS)} == {
            "blind_doc:old-no-task", "blind_doc:old-done", "blind_doc:someone-else",
        }

    def test_annotated_files_left_behind_by_a_deleted_document_form_their_own_units(self, sb):
        add_task(sb, "t-gone", doc_id="doc-gone")                       # 待检文档的行已经不在
        add_task(sb, "t-gone-fresh", doc_id="doc-gone", age_days=2)
        add_task(sb, "t-gone-running", doc_id="doc-gone", status="running")
        add_task(sb, "t-gone-unsettled", doc_id="doc-gone", billing="pending")
        add_task(sb, "t-never-linked", doc_id=None)
        add_document(sb, "doc-kept", age_days=2)
        add_task(sb, "t-kept", doc_id="doc-kept")                       # 文档行还在：批注件归文档单元，这里不单列
        add_task(sb, "t-no-annotated", doc_id="doc-gone", annotated=False)  # 没有批注件的任务没有东西可清

        selected = units(archive.NodeCtx(), include=True)

        assert {tag for tag in selected if tag.startswith(BLIND_TAGS)} == {"blind_annot:t-gone", "blind_annot:t-never-linked"}

    def test_generating_the_annotated_document_counts_as_activity(self, sb, monkeypatch):
        """保留期从最后一次活动起算：用户今天才生成 / 下载批注文档，这份上传件今天就不过期。"""
        upload = add_document(sb, "doc-1")
        make_docx(upload)
        add_task(sb, "t-1", doc_id="doc-1", annotated=False)
        add_report_rows(sb, "t-1")
        ctx = archive.NodeCtx()
        assert "blind_doc:doc-1" in units(ctx, include=True)

        assert api(sb, monkeypatch).post(ANNOTATED).status_code == 200

        assert "blind_doc:doc-1" not in units(ctx, include=True)

    def test_a_document_unit_covers_the_upload_and_the_annotated_files_of_all_its_tasks(self, sb):
        upload = add_document(sb, "doc-1")
        add_task(sb, "t-1", doc_id="doc-1")
        add_task(sb, "t-2", doc_id="doc-1")
        add_task(sb, "t-3", doc_id="doc-1", annotated=False)            # 没生成过批注件
        add_document(sb, "doc-2")
        add_task(sb, "t-other", doc_id="doc-2")
        add_task(sb, "t-lost", doc_id="doc-gone")
        ctx = archive.NodeCtx()

        assert files_of(ctx, archive.BLIND_DOC_UNIT, "doc-1") == sorted(
            [upload.resolve(), sb.annotated(USER, "t-1").resolve(), sb.annotated(USER, "t-2").resolve()])
        assert files_of(ctx, archive.BLIND_ANNOT_UNIT, "t-lost") == [sb.annotated(USER, "t-lost").resolve()]
        assert files_of(ctx, archive.BLIND_DOC_UNIT, "doc-1", user=OTHER) == []   # 归属用户不对：围栏外，一个都不收
        assert asyncio.run(archive.collect_unit_files(
            ctx, {"type": archive.BLIND_DOC_UNIT, "key": "doc-1"}, with_hash=False)) == []  # 没有归属用户：不收


# ---------------------------------------------------------------------------
# 接口（删除之后：批注文档 410、报告照常）与库里的状态
# ---------------------------------------------------------------------------

ANNOTATED = "/api/blind-check/tasks/%s/annotated-document" % "t-1"
REPORT = "/api/blind-check/tasks/%s/report" % "t-1"
VIOLATIONS = "/api/blind-check/tasks/%s/violations" % "t-1"


def api(box, monkeypatch, user=USER) -> TestClient:
    """报告接口与批注文档接口，连同指向临时库的会话。批注接口读到的 workspace 换成临时 workspace。"""
    fake_settings = SimpleNamespace(
        workspace_path=box.ws, blind_check_annotate_max_per_item=0, blind_check_annotate_wait_seconds=0)
    monkeypatch.setattr(annotate_api, "get_settings", lambda: fake_settings)
    assert annotate_api.get_settings() is fake_settings  # 没换掉的话接口会往真实 workspace 里写文件
    app = FastAPI()
    app.include_router(annotate_api.router, prefix="/api")
    app.include_router(blind_check_router, prefix="/api")
    shim = engine_db.AsyncSessionShim(box.session)
    app.dependency_overrides[deps.get_db_session] = lambda: shim
    app.dependency_overrides[deps.get_current_active_user] = lambda: SimpleNamespace(id=user)
    return TestClient(app)


def age_task(box, task_id, days=8):
    """把任务行的 updated_at / 批注件生成时间改到几天前（模拟「批注文档是几天前生成并下载的，之后用户再没动过」；
    接口写任务行时 SQLAlchemy 会把 updated_at 刷成当前时间）。"""
    # 时间按 SQLAlchemy 在 SQLite 上的存法写成字符串（不带时区），与 ORM 写进去的行同一格式
    stamp = fake.days_ago(days).strftime("%Y-%m-%d %H:%M:%S.%f")
    box.session.execute(
        text("UPDATE blind_check_tasks SET updated_at = :stamp, annotated_generated_at = :stamp WHERE id = :id"),
        {"stamp": stamp, "id": task_id},
    )
    box.session.commit()


def db_state(box):
    """归档下线前后要原样保留的东西：文档行、任务行（含两个指向文件的列）、逐项结果与违规记录的行数。"""
    box.session.expire_all()
    document, task = box.session.get(Document, "doc-1"), box.session.get(BlindCheckTask, "t-1")
    count = lambda table: box.session.execute(text("SELECT count(*) FROM %s" % table)).scalar_one()  # noqa: E731
    return (
        (document.id, document.file_path, document.status),
        (task.id, task.document_id, task.annotated_file_path, task.annotated_generated_at, task.status,
         task.billing_status),
        count("blind_check_item_results"), count("blind_check_violations"),
    )


class TestOffload:
    def test_expired_files_are_deleted_while_the_task_the_report_and_the_links_stay(self, sb, monkeypatch):
        upload = add_document(sb, "doc-1")
        add_task(sb, "t-1", doc_id="doc-1")
        add_report_rows(sb, "t-1")
        fresh = add_document(sb, "doc-fresh", age_days=1)              # 还没到 7 天
        add_document(sb, "doc-other", user=OTHER)                      # 另一个用户的到期上传件
        project_file = sb.write(sb.path(USER, "project-x", "bid.docx"))  # 与暗标无关的文件
        http = api(sb, monkeypatch)
        before_state, before_report = db_state(sb), http.get(REPORT).json()
        assert before_report["status"] == "completed" and before_report["summary"]["total_violations"] == 1

        result = run_batch(sb, include=True)

        assert not upload.exists() and not sb.annotated(USER, "t-1").exists()
        assert not sb.blind_dir(OTHER).exists()                         # 那个用户的暗标目录清空后一并收掉
        assert fresh.is_file() and sb.blind_dir(USER).is_dir() and project_file.is_file()
        assert not sb.blind_dir(USER).joinpath("annotated").exists()   # 批注件目录空了也收掉
        # 删文件不删库：文档行与任务行一个字段都没动，document_id 与批注件两列保持原值（与审查对 documents 的口径一致）
        assert db_state(sb) == before_state
        after = http.get(REPORT)
        assert after.status_code == 200 and after.json() == before_report
        manifest = json.loads((sb.staging / "batch-blind" / "batch_manifest.json").read_text(encoding="utf-8"))
        assert manifest["include_blind_check"] is True
        assert sorted(u["type"] for u in manifest["units"]) == ["blind_doc", "blind_doc"]
        assert result["skipped"] == [] and result["files_deleted"] == 3


class TestDownloadClosedAfterOffload:
    """文件归档下线之后：批注文档的生成与下载都回 410，报告接口照常返回（报告只读库）。"""

    def test_annotated_document_that_was_offloaded_is_410_and_the_report_still_works(self, sb, monkeypatch):
        upload = add_document(sb, "doc-1")
        make_docx(upload)
        add_task(sb, "t-1", doc_id="doc-1", annotated=False)           # 批注件由接口自己生成（不预先造文件）
        add_report_rows(sb, "t-1")
        http = api(sb, monkeypatch)
        made = http.post(ANNOTATED)                                    # 到期之前：能生成、能下载
        assert made.status_code == 200 and made.json()["comment_count"] == 1  # 每处问题一条批注，没有文首汇总
        download = http.get(ANNOTATED)
        assert download.status_code == 200 and download.content[:2] == b"PK"
        age_task(sb, "t-1")                                            # 下载之后又过了 8 天
        before_report = http.get(REPORT).json()

        run_batch(sb, include=True)

        for response in (http.get(ANNOTATED), http.post(ANNOTATED)):
            assert response.status_code == 410, response.text
            assert "已归档下线" in response.json()["detail"]
        assert http.get(REPORT).status_code == 200 and http.get(REPORT).json() == before_report
        assert http.get(VIOLATIONS).status_code == 200

    def test_upload_offloaded_before_any_annotated_document_existed_is_410(self, sb, monkeypatch):
        add_document(sb, "doc-1")
        add_task(sb, "t-1", doc_id="doc-1", annotated=False)           # 用户从没下载过批注文档
        add_report_rows(sb, "t-1")
        http = api(sb, monkeypatch)
        before_report = http.get(REPORT).json()

        run_batch(sb, include=True)

        for response in (http.get(ANNOTATED), http.post(ANNOTATED)):
            assert response.status_code == 410, response.text
            assert "待检文档已不存在" in response.json()["detail"]
        assert http.get(REPORT).status_code == 200 and http.get(REPORT).json() == before_report
        assert db_state(sb)[1][2] is None                               # 没有为了生成批注件去改任务行

    def test_restoring_the_archived_unit_brings_the_download_back(self, sb, monkeypatch):
        upload = add_document(sb, "doc-1")
        make_docx(upload)
        add_task(sb, "t-1", doc_id="doc-1", annotated=False)
        add_report_rows(sb, "t-1")
        http = api(sb, monkeypatch)
        assert http.post(ANNOTATED).status_code == 200
        age_task(sb, "t-1")
        run_batch(sb, include=True)
        assert http.get(ANNOTATED).status_code == 410
        batch = sb.staging / "batch-blind"
        manifest = json.loads((batch / "batch_manifest.json").read_text(encoding="utf-8"))

        tar_path = batch / "restored.tar"                               # restore 的节点侧：把解密后的包抽回 workspace
        assert archive.openssl_local("-d", batch / manifest["units"][0]["archive"], tar_path, fake.PASSPHRASE).returncode == 0
        archive.cmd_node_extract(SimpleNamespace(tar=str(tar_path)))

        # 批注件连同它的锚点表（页面预览用）一起还原：回来的是完整的一对，下载直接给缓存的文件
        restored = sb.annotated(USER, "t-1")
        assert upload.is_file() and restored.is_file()
        assert restored.with_name(restored.name[:-len(".docx")] + ".anchors.json").is_file()
        before = restored.stat().st_mtime_ns
        assert http.get(ANNOTATED).status_code == 200                   # 库里的两列没动过，文件回来了下载就恢复
        assert http.post(ANNOTATED).json()["cached"] is True and restored.stat().st_mtime_ns == before


# ---------------------------------------------------------------------------
# 三重门
# ---------------------------------------------------------------------------


def archive_only(box, name="batch-blind"):
    """只做到「远端打包」这一步（不验证、不删除）。"""
    archive.cmd_node_archive(SimpleNamespace(batch_id=name, retention_days=DAYS, max_bytes=None, include_blind_check=True))
    return box.staging / name


def purge(box, name="batch-blind"):
    archive.cmd_node_purge(SimpleNamespace(batch_id=name))
    return json.loads((box.staging / name / "purge_result.json").read_text(encoding="utf-8"))


class TestThreeGates:
    def test_without_a_locally_verified_receipt_nothing_is_deleted(self, sb):
        upload = add_document(sb, "doc-1")
        add_task(sb, "t-1", doc_id="doc-1")
        archive_only(sb)

        with pytest.raises(SystemExit) as caught:
            purge(sb)

        assert "缺 receipt.json" in str(caught.value.code)
        assert upload.is_file() and sb.annotated(USER, "t-1").is_file()

    def test_failed_local_verification_refuses_the_deletion(self, sb):
        upload = add_document(sb, "doc-1")
        add_task(sb, "t-1", doc_id="doc-1")
        batch = archive_only(sb)

        receipt = archive.verify_batch(batch, "wrong-passphrase")      # 门 1：口令不对，解密验证不通过
        assert receipt["ok"] is False
        with pytest.raises(SystemExit) as caught:
            purge(sb)

        assert "receipt 校验未通过" in str(caught.value.code)
        assert upload.is_file() and sb.annotated(USER, "t-1").is_file()

    def test_tampered_staged_package_refuses_the_deletion(self, sb):
        upload = add_document(sb, "doc-1")
        add_task(sb, "t-1", doc_id="doc-1")
        batch = archive_only(sb)
        assert archive.verify_batch(batch, fake.PASSPHRASE)["ok"] is True
        package = batch / json.loads((batch / "batch_manifest.json").read_text(encoding="utf-8"))["units"][0]["archive"]
        package.write_bytes(package.read_bytes() + b"tampered")       # 门 2：暂存包与清单 / 回执对不上

        with pytest.raises(SystemExit) as caught:
            purge(sb)

        assert "暂存包校验失败" in str(caught.value.code)
        assert upload.is_file() and sb.annotated(USER, "t-1").is_file()

    def test_a_check_started_after_archiving_blocks_the_deletion(self, sb):
        """门 3：打包之后、删除之前，用户又在这份文档上发起了检查——这个单元整个跳过，文件一个不动。"""
        upload = add_document(sb, "doc-1")
        add_task(sb, "t-1", doc_id="doc-1")
        archive_only(sb)
        assert archive.verify_batch(sb.staging / "batch-blind", fake.PASSPHRASE)["ok"] is True
        add_task(sb, "t-2", doc_id="doc-1", status="running", age_days=0, annotated=False)

        result = purge(sb)

        assert result["skipped"] == [{"unit": "blind_doc:doc-1", "reason": "重新活跃"}]
        assert result["files_deleted"] == 0
        assert upload.is_file() and sb.annotated(USER, "t-1").is_file()

    @pytest.mark.parametrize("old_batch", [False, True], ids=["flag-off", "key-missing"])
    def test_purge_rechecks_blind_units_only_when_the_batch_says_it_included_them(self, sb, old_batch):
        """删除前的逐单元复查范围以批次清单为准：清单说不含暗标单元（或像旧批次一样没有这个键）时，
        清单里的暗标单元不复查、不删除。"""
        upload = add_document(sb, "doc-1")
        add_task(sb, "t-1", doc_id="doc-1")
        batch = archive_only(sb)
        assert archive.verify_batch(batch, fake.PASSPHRASE)["ok"] is True
        manifest_path = batch / "batch_manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["include_blind_check"] is True and [u["type"] for u in manifest["units"]] == ["blind_doc"]
        if old_batch:
            del manifest["include_blind_check"]
        else:
            manifest["include_blind_check"] = False
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        result = purge(sb)

        assert result["skipped"] == [{"unit": "blind_doc:doc-1", "reason": "重新活跃"}]
        assert result["files_deleted"] == 0
        assert upload.is_file() and sb.annotated(USER, "t-1").is_file()


# ---------------------------------------------------------------------------
# 路径围栏：暗标单元只收集落在本用户 _blind_check/ 里的文件
# ---------------------------------------------------------------------------


class TestBlindFence:
    def test_predicate(self, sb, tmp_path):
        ctx = archive.NodeCtx()
        inside = sb.write(sb.blind_dir(USER) / "a.docx")
        nested = sb.write(sb.annotated(USER, "t-1"))

        assert ctx.in_blind_dir(inside, USER) and ctx.in_blind_dir(nested, USER)
        assert not ctx.in_blind_dir(inside, OTHER)                               # 同一个文件，对别的用户不算
        assert not ctx.in_blind_dir(sb.blind_dir(USER), USER)                    # 目录本身不算（只收文件）
        assert not ctx.in_blind_dir(sb.blind_dir(OTHER) / "b.docx", USER)        # 别的用户的 _blind_check
        assert not ctx.in_blind_dir(sb.path(USER, "project-a", "c.docx"), USER)  # 同一用户的别的目录
        assert not ctx.in_blind_dir(sb.ws / "knowledge" / "k.docx", USER)        # 知识库
        assert not ctx.in_blind_dir(sb.path(USER, "_blind_check-old", "d.docx"), USER)  # 名字像、不是它
        outside = sb.write(tmp_path / "elsewhere" / "e.docx")
        assert not ctx.in_blind_dir(outside, USER)                               # workspace 之外
        # 路径写法里带 ..：按 resolve 之后落在哪儿算
        assert ctx.in_blind_dir(sb.blind_dir(USER) / "annotated" / ".." / "a.docx", USER)
        assert not ctx.in_blind_dir(sb.blind_dir(USER) / ".." / "project-a" / "c.docx", USER)

    def test_registered_paths_outside_the_blind_check_dir_are_neither_archived_nor_deleted(self, sb, tmp_path, capsys):
        """documents 的路径列、任务的批注件列登记错了位置（别的目录、别的用户、knowledge、workspace 之外）：
        这些文件不归档也不删除，工具不中止，同一批里登记正确的照常处理。"""
        wrong_places = [
            sb.write(sb.path(USER, "project-a", "bid.docx")),
            sb.write(sb.blind_dir(OTHER) / "not-mine.docx"),
            sb.write(sb.ws / "knowledge" / "rule.docx"),
            sb.write(tmp_path / "elsewhere" / "outside.docx"),
        ]
        for n, place in enumerate(wrong_places):
            add_document(sb, "doc-wrong-%d" % n, path=place)                    # 上传件登记在围栏外
        good = add_document(sb, "doc-1")
        add_task(sb, "t-1", doc_id="doc-1")
        add_task(sb, "t-2", doc_id="doc-1", annotated=False)
        stray = sb.write(sb.path(USER, "project-a", "stray-annotated.docx"))
        sb.session.execute(text("UPDATE blind_check_tasks SET annotated_file_path = :p WHERE id = 't-2'"), {"p": str(stray)})
        sb.session.commit()

        result = run_batch(sb, include=True)

        assert all(place.is_file() for place in wrong_places) and stray.is_file()
        assert not good.exists() and not sb.annotated(USER, "t-1").exists()
        assert result["files_deleted"] == 2 and result["skipped"] == []
        # 每个围栏外的路径都留了痕（盘点 / 打包 / 删除前各收集一次）；knowledge 下的文件由更早的「绝不碰知识库」拦下，不走这条日志
        logged = capsys.readouterr().err
        assert logged.count("[blind_fence_skip]") >= len(wrong_places)
        assert all(str(place.resolve()) in logged for place in wrong_places[:2] + wrong_places[3:])
        assert str(stray.resolve()) in logged
        assert str((sb.ws / "knowledge" / "rule.docx").resolve()) not in logged


# ---------------------------------------------------------------------------
# 开关的传递：命令行 → 向导 / 只读盘点 → 节点模式（外部动作全部替换成记录调用的桩）
# ---------------------------------------------------------------------------


class TestCliWiring:
    @pytest.mark.parametrize(
        "argv, entry, expected",
        [
            (["plan"], "cmd_plan", False),
            (["plan", "--include-blind-check"], "cmd_plan", True),
            (["run"], "cmd_run", False),
            (["run", "--include-blind-check"], "cmd_run", True),
            (["__node", "plan"], "cmd_node_plan", False),
            (["__node", "plan", "--include-blind-check"], "cmd_node_plan", True),
            (["__node", "archive"], "cmd_node_archive", False),
            (["__node", "archive", "--include-blind-check"], "cmd_node_archive", True),
        ],
    )
    def test_the_flag_is_opt_in_on_every_entry_point(self, monkeypatch, argv, entry, expected):
        seen = []
        for name in ("cmd_run", "cmd_plan", "cmd_node_plan", "cmd_node_archive"):
            monkeypatch.setattr(archive, name, lambda args, _name=name: seen.append((_name, args.include_blind_check)))
        monkeypatch.setattr(archive.sys, "argv", ["archive_bids.py"] + argv)

        archive.main()

        assert seen == [(entry, expected)]

    @pytest.mark.parametrize("enabled", [True, False])
    def test_the_wizard_passes_the_flag_to_the_plan_and_the_archive_steps_alike(self, monkeypatch, tmp_path, capsys, enabled):
        """向导里「只读计划」与「远端打包」必须按同一个范围走：计划里看到什么，打包的就是什么。"""
        calls = []
        for name, stub in {
            "load_cfg": lambda: {}, "save_cfg": lambda cfg: None,
            "apply_saved_ssh": lambda cfg, target: None, "ensure_ssh": lambda target, cfg, assume_yes=False: None,
            "get_passphrase": lambda: "pw", "ask_yes": lambda prompt, assume_yes=False: True,
            "pull_batch": lambda target, batch_id, local_dir: None,
            "verify_batch": lambda local_dir, passphrase: {"ok": True, "units": [{"unit_id": "u1", "ok": True}]},
            "scp_to": lambda target, local, remote_dir: calls.append(("scp", local.name)),
        }.items():
            monkeypatch.setattr(archive, name, stub)

        def node_json(target, node_args, pass_env=None):
            calls.append(tuple(node_args))
            kind = node_args[0]
            if kind == "env-info":
                return {"hostname": "node", "workspace_root": "/", "staging_free": 1, "openssl": "x"}
            if kind == "plan":
                return {"retention_days": 7, "include_blind_check": "--include-blind-check" in node_args, "blockers": {},
                        "units": [{"type": "blind_doc", "key": "d", "last_activity": None, "files": 1, "bytes": 1}],
                        "total_units": 1, "total_files": 1, "total_bytes": 1}
            if kind == "archive":
                return {"batch_id": "b1", "units": 1, "total_files": 1, "total_bytes": 1}
            return {"files_deleted": 1, "bytes_freed": 1, "cache_files_deleted": 0, "cache_bytes_freed": 0, "skipped": []}

        monkeypatch.setattr(archive, "node_json", node_json)
        flag = ["--include-blind-check"] if enabled else []

        archive.cmd_run(SimpleNamespace(
            target="prod", archive_root=str(tmp_path / "archive"), retention_days=DAYS, max_gb=None, plan_only=False,
            no_purge=False, yes=True, include_blind_check=enabled, ssh_host=None, ssh_jump=None, ssh_identity=None))

        assert [c for c in calls if c != ("scp", "receipt.json")] == [
            ("env-info",),
            ("plan", "--retention-days", "7", *flag),
            ("archive", "--retention-days", "7", *flag),
            ("purge", "--batch-id", "b1"),
        ]
        assert calls.count(("scp", "receipt.json")) == 1                 # 回执回传之后才删除
        assert ("含暗标上传件与批注件" if enabled else "不含暗标上传件与批注件") in capsys.readouterr().out
