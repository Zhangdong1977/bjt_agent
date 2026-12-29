"""图片预识别加固单测（doc 33 号 1.5 / 4.1.1 / 4.1.2 / 4.3）。纯单测，不连 PG/Redis。

- 假 session：按语句类型应答（select 已有标签行 / 执行 upsert），记录写入；
- 假 OCR：可编程成功/失败、计数调用次数；
- 真实临时图片（Pillow 生成）：验证装饰图预筛的尺寸判定；
- 假 Redis：字典实现 SET NX EX / EVAL（锁的 compare-and-delete）。
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

import backend.services.image_annotation as ia
from backend.services.image_annotation import (
    STATUS_DECORATIVE,
    STATUS_FAILED,
    STATUS_OK,
    ProjectPreannotateLock,
    is_decorative_image,
    preannotate_project_documents,
    rule_prefix,
    rules_need_images,
)


# ---------------------------------------------------------------------------
# 4.1.1 按规则选图
# ---------------------------------------------------------------------------
class TestRulesNeedImages:
    def test_prefix_extracted_from_filename(self):
        assert rule_prefix("E001 签字盖章检查.md") == "E001"
        assert rule_prefix("A011 名称与编号一致性检查.md") == "A011"
        assert rule_prefix("/any/dir/B001 资格项检查.md") == "B001"
        assert rule_prefix("规则文档.md") is None
        assert rule_prefix("") is None
        assert rule_prefix(None) is None

    def test_all_text_rules_skip(self):
        assert rules_need_images(["A001 检查投标文件填写完整性.md", "A003 基本招标要求符合性检查.md"]) is False
        assert rules_need_images(["A012 承诺与声明专项检查.md", "A013 语言与逻辑检查.md"]) is False

    def test_e001_is_not_skipped(self):
        assert rules_need_images(["A001 检查投标文件填写完整性.md", "E001 签字盖章检查.md"]) is True

    def test_unknown_prefix_defaults_to_needing_images(self):
        assert rules_need_images(["Z999 某个未登记的新规则.md"]) is True
        assert rules_need_images(["无法解析前缀的文件名.md"]) is True

    def test_none_or_empty_keeps_full_preannotation(self):
        assert rules_need_images(None) is True
        assert rules_need_images([]) is True

    def test_registered_table_covers_every_rule_doc_in_repo(self):
        """rules-all 下每个规则文档的前缀都必须在登记表里（新规则上线须登记）。"""
        rules_dir = Path(__file__).resolve().parents[2] / "docs" / "rules-all"
        if not rules_dir.is_dir():
            pytest.skip("rules-all not present")
        for md in sorted(rules_dir.glob("*.md")):
            prefix = rule_prefix(md.name)
            assert prefix in ia._RULE_PREFIX_NEEDS_IMAGES, f"未登记的规则前缀: {md.name}"

    @pytest.mark.parametrize(
        "prefix,expected",
        [("A005", True), ("A006", True), ("A007", True), ("A009", True), ("B001", True),
         ("C002", True), ("D001", True), ("D002", True), ("D003", True), ("E001", True),
         ("A001", False), ("A002", False), ("A003", False), ("A004", False), ("A008", False),
         ("A010", False), ("A011", False), ("A012", False), ("A013", False), ("C001", False)],
    )
    def test_registered_table_values(self, prefix, expected):
        assert ia._RULE_PREFIX_NEEDS_IMAGES[prefix] is expected


# ---------------------------------------------------------------------------
# 4.1.2 装饰图预筛
# ---------------------------------------------------------------------------
def _make_png(path: Path, size: tuple[int, int], *, fill_bytes: int = 0) -> Path:
    img = Image.new("RGB", size, (255, 255, 255))
    img.save(path)
    if fill_bytes:
        with path.open("ab") as fh:   # 追加字节把文件撑大，像素尺寸不变
            fh.write(b"\0" * fill_bytes)
    return path


class TestDecorativePreFilter:
    def test_small_image_with_logo_alt_is_decorative(self, tmp_path):
        p = _make_png(tmp_path / "image_1.png", (40, 40))
        assert is_decorative_image(p, alt="公司logo", context_text=None) is True

    def test_small_image_with_business_license_alt_is_not_decorative(self, tmp_path):
        """小图但 alt 是「营业执照」→ 不标（文本没命中装饰词表）。"""
        p = _make_png(tmp_path / "image_2.png", (40, 40))
        assert is_decorative_image(p, alt="营业执照", context_text="营业执照副本") is False

    def test_large_image_with_logo_alt_is_not_decorative(self, tmp_path):
        """大图（字节大且像素大）+ logo alt → 不标（两个条件须同时满足）。"""
        p = _make_png(tmp_path / "image_3.png", (1200, 900), fill_bytes=40_000)
        assert is_decorative_image(p, alt="公司logo") is False

    def test_known_boundary_big_pixels_tiny_bytes_is_decorative(self, tmp_path):
        """已知边界：像素不小但文件极小（纯色/近乎空白的 PNG）+ logo alt → 会标。

        PNG 无损压缩，字节小意味着内容少；且 alt 已明确写了 logo。这是设计上
        接受的取舍（见报告「拿不准的地方」），把行为固定下来，改动时必须显式确认。
        """
        p = _make_png(tmp_path / "image_3b.png", (1200, 900))
        assert p.stat().st_size < ia._DECOR_MAX_BYTES
        assert is_decorative_image(p, alt="公司logo") is True

    def test_no_text_hit_never_decorative_even_if_tiny(self, tmp_path):
        p = _make_png(tmp_path / "image_4.png", (8, 8))
        assert is_decorative_image(p, alt=None, context_text=None) is False
        assert is_decorative_image(p, alt="陕西中信泽建设工程有限公司25(1)_25") is False

    def test_neighbouring_text_counts_as_text_hit(self, tmp_path):
        """alt 无语义但邻近文字写明「页眉 logo」且文件很小 → 标。"""
        p = _make_png(tmp_path / "image_5.png", (30, 30))
        assert is_decorative_image(p, alt="image_5", context_text="页眉 logo") is True

    def test_small_bytes_large_pixels_decorative(self, tmp_path):
        """字节数很小（即使像素不小）也满足大小条件。"""
        p = _make_png(tmp_path / "image_6.png", (400, 400))  # 纯色 PNG 压缩后 < 10KB
        assert p.stat().st_size < ia._DECOR_MAX_BYTES
        assert is_decorative_image(p, alt="箭头") is True

    def test_large_bytes_small_pixels_decorative(self, tmp_path):
        """字节数大但像素最短边很小 → 也满足大小条件。"""
        p = _make_png(tmp_path / "image_7.png", (60, 60), fill_bytes=20_000)
        assert p.stat().st_size >= ia._DECOR_MAX_BYTES
        assert is_decorative_image(p, alt="icon") is True

    def test_large_bytes_large_pixels_not_decorative(self, tmp_path):
        p = _make_png(tmp_path / "image_8.png", (600, 600), fill_bytes=20_000)
        assert is_decorative_image(p, alt="图标") is False

    def test_size_unreadable_falls_back_to_bytes_only(self, tmp_path):
        """尺寸读不出（损坏文件）时只比字节数：小文件仍可标，大文件不标。"""
        small = tmp_path / "broken_small.png"
        small.write_bytes(b"not an image")
        big = tmp_path / "broken_big.png"
        big.write_bytes(b"not an image" + b"\0" * 20_000)
        assert is_decorative_image(small, alt="分隔线") is True
        assert is_decorative_image(big, alt="分隔线") is False

    def test_english_keywords_need_word_boundary(self, tmp_path):
        """'line'/'arrow'/'border' 必须整词匹配：deadline / outline / benchmark 不算。"""
        p = _make_png(tmp_path / "image_9.png", (20, 20))
        assert is_decorative_image(p, alt="deadline") is False
        assert is_decorative_image(p, alt="outline") is False
        assert is_decorative_image(p, alt="benchmark") is False
        assert is_decorative_image(p, alt="arrow") is True
        assert is_decorative_image(p, alt="Arrow-right") is True

    def test_missing_file_is_not_decorative(self, tmp_path):
        assert is_decorative_image(tmp_path / "nope.png", alt="logo") is False


class TestLoadImageHints:
    def test_alt_and_neighbouring_text_extracted(self, tmp_path):
        md = tmp_path / "doc_parsed.md"
        md.write_text(
            "第一章 概述\n"
            "![页眉 logo](doc_images/image_1.png)\n"
            "营业执照\n"
            "![](doc_images/image_2.png)\n"
            "![公司 \\[盖章\\] 图标](doc_images/image_3.png)\n",
            encoding="utf-8",
        )
        hints = ia._load_image_hints(str(md))
        assert set(hints) == {"image_1.png", "image_2.png", "image_3.png"}
        alt1, ctx1 = hints["image_1.png"]
        assert alt1 == "页眉 logo"
        assert "第一章 概述" in ctx1 and "营业执照" in ctx1
        alt2, _ = hints["image_2.png"]
        assert alt2 is None
        alt3, _ = hints["image_3.png"]
        assert alt3 == "公司 [盖章] 图标"   # 反斜杠转义已还原

    def test_missing_md_returns_empty(self, tmp_path):
        assert ia._load_image_hints(None) == {}
        assert ia._load_image_hints(str(tmp_path / "absent.md")) == {}


# ---------------------------------------------------------------------------
# 假对象
# ---------------------------------------------------------------------------
class FakeOCR:
    """可编程 OCR：``fail_names`` 里的图返回 success=False。"""

    def __init__(self, fail_names: set[str] | None = None, text: str = "营业执照 统一社会信用代码 91610302"):
        self.calls: list[str] = []
        self.fail_names = fail_names or set()
        self.text = text

    async def execute(self, prompt: str = None, image_source: str = None, **kwargs):
        name = Path(image_source).name
        self.calls.append(name)
        if name in self.fail_names:
            return _Result(success=False, content="")
        return _Result(success=True, content=self.text)


@dataclasses.dataclass
class _Result:
    success: bool
    content: str


class FakeResult:
    def __init__(self, scalars_all=None, rowcount=0):
        self._scalars_all = scalars_all or []
        self.rowcount = rowcount

    def scalars(self):
        return self

    def all(self):
        return list(self._scalars_all)


@dataclasses.dataclass
class FakeDoc:
    id: str
    original_filename: str
    parsed_images_dir: str
    parsed_markdown_path: str | None = None
    status: str = "parsed"


@dataclasses.dataclass
class _Dialect:
    name: str = "postgresql"


@dataclasses.dataclass
class _Bind:
    dialect: _Dialect = dataclasses.field(default_factory=_Dialect)


def _first_param(params: dict, name: str):
    """取编译参数里第一个名为 ``name``（可带 SQLAlchemy 的 ``_1`` 等后缀）的值。"""
    for key, value in params.items():
        if key == name or key.startswith(name + "_"):
            return value
    return None


def _rows_from_compiled_params(params: dict) -> list[dict]:
    """把 SQLAlchemy 2.x 多行 INSERT 的扁平编译参数还原成逐行字典。

    键形如 ``document_id_m0`` / ``image_name_m1``（``_m<N>`` 是行号）；单行插入
    没有后缀。审计列（created_at/updated_at，值为 None）由 ORM 自动补入，一并忽略。
    """
    rows: dict[int, dict] = {}
    for key, value in params.items():
        if key.endswith("_m0") or "_m" in key:
            name, _, suffix = key.rpartition("_m")
            idx = int(suffix)
        else:
            name, idx = key, 0
        rows.setdefault(idx, {})[name] = value
    return [rows[i] for i in sorted(rows)]


class FakeSession:
    """按语句类型应答的假 AsyncSession。

    - ``select(Document)`` → ``docs``；
    - ``select(DocumentImageAnnotation.image_name) where document_id=?`` → 该文档已有行；
    - ``select(DocumentImageAnnotation) where status='ok'`` → ``ok_rows``；
    - ``insert(...).on_conflict_do_nothing(...)`` → 记录写入，返回实际插入行数；
      ``conflict_names`` 里的 (doc_id, image_name) 视为已存在（DO NOTHING 跳过）；
    - ``no_unique_index=True`` 时 insert 抛「no unique or exclusion constraint」
      （模拟 create_all 建表却没跑迁移 050 的环境）。
    """
    def __init__(self, *, docs=None, existing=None, ok_rows=None, conflict_names=None,
                 no_unique_index=False, dialect="postgresql"):
        self.docs = docs or []
        self.existing = {k: set(v) for k, v in (existing or {}).items()}   # doc_id -> {image_name}
        self.ok_rows = {k: list(v) for k, v in (ok_rows or {}).items()}     # doc_id -> [rows]
        self.conflict_names = set(conflict_names or ())
        self.no_unique_index = no_unique_index
        self._bind = _Bind(_Dialect(dialect))
        self.inserted: list[tuple[str, str, str]] = []   # (doc_id, image_name, status)
        self.added: list = []
        self.commits = 0
        self.rollbacks = 0
        self.executed: list = []

    def get_bind(self):
        return self._bind

    async def execute(self, stmt):
        self.executed.append(stmt)
        text = " ".join(str(stmt).split())
        params = {}
        try:
            params = stmt.compile().params
        except Exception:  # noqa: BLE001
            pass
        doc_id = _first_param(params, "document_id")
        if text.startswith("SELECT documents."):
            return FakeResult(scalars_all=self.docs)
        if text.startswith("SELECT document_image_annotations.image_name"):
            return FakeResult(scalars_all=sorted(self.existing.get(doc_id, set())))
        if text.startswith("SELECT document_image_annotations."):
            return FakeResult(scalars_all=list(self.ok_rows.get(doc_id, [])))
        if text.startswith("INSERT INTO document_image_annotations"):
            if self.no_unique_index:
                raise RuntimeError(
                    'there is no unique or exclusion constraint matching the ON CONFLICT specification'
                )
            n = 0
            for p in _rows_from_compiled_params(params):
                key = (p["document_id"], p["image_name"])
                if key in self.conflict_names:
                    continue
                self.inserted.append((p["document_id"], p["image_name"], p["status"]))
                self.existing.setdefault(p["document_id"], set()).add(p["image_name"])
                # 如实模拟「insert 后 select 能回读到」：status=ok 的行进 ok_rows
                if p["status"] == STATUS_OK:
                    self.ok_rows.setdefault(p["document_id"], []).append(
                        SimpleNamespace(image_name=p["image_name"], status=STATUS_OK,
                                        label=p.get("label"), summary=p.get("summary"))
                    )
                n += 1
            return FakeResult(rowcount=n)
        raise AssertionError(f"unexpected statement: {text[:80]}")

    def add_all(self, rows):
        for r in rows:
            self.inserted.append((r.document_id, r.image_name, r.status))
        self.added.extend(rows)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


class FakeLockRedis:
    """字典版 Redis：SET NX EX / EVAL(compare-and-delete)。"""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.fail = False

    def set(self, key, value, nx=False, ex=None):
        if self.fail:
            raise ConnectionError("redis down")
        if nx and key in self.store:
            return None
        self.store[key] = value
        return "OK"

    def eval(self, script, numkeys, *args):
        (key, token) = args
        if self.store.get(key) == token:
            self.store.pop(key, None)
            return 1
        return 0


class _Settings:
    image_preannotate_enabled = True
    image_preannotate_concurrency = 2
    image_preannotate_max_images_per_task = 3000
    redis_url = "redis://fake:6379/0"


@pytest.fixture
def patched(monkeypatch):
    """把 preannotate 用到的外部依赖（配置 / 用量上下文 / Redis / store）换成假的。"""
    monkeypatch.setattr(ia, "get_settings", lambda: _Settings())
    monkeypatch.setattr(ia, "_build_usage_context", _fake_usage_context)
    monkeypatch.setattr(ia, "set_usage_context", lambda ctx: "token")
    monkeypatch.setattr(ia, "reset_usage_context", lambda token: None)
    monkeypatch.setattr(ia, "_get_preannotate_redis", lambda: None)
    monkeypatch.setattr(ia, "_OCR_BATCH_SIZE", 2)
    monkeypatch.setattr(ia, "_PROGRESS_EVERY", 1)
    ia.clear_annotation_store()
    yield
    ia.clear_annotation_store()


async def _fake_usage_context(session, user_id, task_id, project_id):
    return dataclasses.replace(_UsageCtx(), seal_required=True)   # 会被生产代码 replace 成 False


@dataclasses.dataclass
class _UsageCtx:
    seal_required: bool = False


@pytest.fixture
def ocr(monkeypatch):
    """把 BaiduOcrTool 换成 FakeOCR（生产代码是函数内延迟 import，patch sys.modules 即生效）。"""
    import sys

    tool = FakeOCR()

    class _FakeOcrModule:
        BaiduOcrTool = staticmethod(lambda: tool)

    monkeypatch.setitem(sys.modules, "backend.agent.tools.baidu_ocr", _FakeOcrModule)
    return tool


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
class TestPreannotate:
    async def test_disabled_returns_skipped(self, patched, monkeypatch):
        class _Off:
            image_preannotate_enabled = False
            redis_url = ""
        monkeypatch.setattr(ia, "get_settings", lambda: _Off())
        stats = await preannotate_project_documents(FakeSession(), "p", "u", "t")
        assert stats == {"docs": 0, "new": 0, "failed": 0, "skipped": "disabled"}

    async def test_all_text_rules_skip_without_touching_ocr(self, patched, ocr):
        session = FakeSession(docs=[FakeDoc("d1", "bid.docx", "/nonexistent")])
        stats = await preannotate_project_documents(
            session, "p", "u", "t",
            rule_docs=["A001 检查投标文件填写完整性.md", "A008 投标报价检查.md"],
        )
        assert stats["skipped"] == "no_image_rules"
        assert ocr.calls == []

    async def test_e001_rule_does_not_skip(self, patched, ocr, tmp_path):
        await _make_project(tmp_path, ["image_1.png"])
        doc = FakeDoc("d1", "bid.docx", str(tmp_path / "bid_images"), str(tmp_path / "bid_parsed.md"))
        session = FakeSession(docs=[doc])
        stats = await preannotate_project_documents(
            session, "p", "u", "t", rule_docs=["E001 签字盖章检查.md"],
        )
        assert "skipped" not in stats
        assert ocr.calls == ["image_1.png"]

    async def test_rule_docs_none_keeps_full(self, patched, ocr, tmp_path):
        await _make_project(tmp_path, ["image_1.png", "image_2.png"])
        doc = FakeDoc("d1", "bid.docx", str(tmp_path / "bid_images"), str(tmp_path / "bid_parsed.md"))
        stats = await preannotate_project_documents(FakeSession(docs=[doc]), "p", "u", "t")
        assert stats["new"] == 2 and len(ocr.calls) == 2

    async def test_existing_rows_are_cached_and_not_reocred(self, patched, ocr, tmp_path):
        """1.5 验收：后到的任务全部命中已有行 → new=0、cached=N、零 OCR。"""
        await _make_project(tmp_path, ["image_1.png", "image_2.png"])
        doc = FakeDoc("d1", "bid.docx", str(tmp_path / "bid_images"), str(tmp_path / "bid_parsed.md"))
        session = FakeSession(docs=[doc], existing={"d1": {"image_1.png", "image_2.png"}})
        stats = await preannotate_project_documents(session, "p", "u", "t")
        assert stats["new"] == 0 and stats["cached"] == 2 and ocr.calls == []

    async def test_ocr_failure_lands_failed_row(self, patched, ocr, tmp_path):
        await _make_project(tmp_path, ["image_1.png", "image_2.png"])
        ocr.fail_names = {"image_2.png"}
        doc = FakeDoc("d1", "bid.docx", str(tmp_path / "bid_images"), str(tmp_path / "bid_parsed.md"))
        session = FakeSession(docs=[doc])
        stats = await preannotate_project_documents(session, "p", "u", "t")
        assert (stats["new"], stats["failed"]) == (2, 1)
        assert ("d1", "image_2.png", STATUS_FAILED) in session.inserted

    async def test_progress_reported_with_done_and_total(self, patched, ocr, tmp_path):
        await _make_project(tmp_path, [f"image_{i}.png" for i in range(1, 6)])
        doc = FakeDoc("d1", "bid.docx", str(tmp_path / "bid_images"), str(tmp_path / "bid_parsed.md"))
        seen = []

        async def on_progress(done: int, total: int) -> None:
            seen.append((done, total))

        await preannotate_project_documents(
            FakeSession(docs=[doc]), "p", "u", "t", on_progress=on_progress,
        )
        assert seen[0] == (0, 5)
        assert seen[-1] == (5, 5)
        assert all(t == 5 for _, t in seen)
        assert seen == sorted(seen), "done 应单调不减"

    async def test_progress_never_goes_backwards_when_a_doc_fails(self, patched, ocr, tmp_path):
        """文档 A 处理途中抛异常、文档 B 正常：B 的进度不得低于 A 已报过的值。

        回归：A 失败时进度基数没前进，B 第一批完成后 done 会「回退」。
        """
        import shutil
        a_dir = tmp_path / "a_images"
        a_dir.mkdir()
        for i in range(1, 5):                       # A: 4 张（2 批）
            _make_png(a_dir / f"image_{i}.png", (300, 200), fill_bytes=20_000)
        await _make_project(tmp_path, ["b_1.png", "b_2.png", "b_3.png"])   # B: 3 张
        # _make_project 把图写进 bid_images；改名为 b_images 以免与 a 冲突
        b_dir = tmp_path / "b_images"
        shutil.move(str(tmp_path / "bid_images"), str(b_dir))
        (tmp_path / "a_parsed.md").write_text("# A\n", encoding="utf-8")
        (tmp_path / "b_parsed.md").write_text("# B\n", encoding="utf-8")
        doc_a = FakeDoc("dA", "a.docx", str(a_dir), str(tmp_path / "a_parsed.md"))
        doc_b = FakeDoc("dB", "b.docx", str(b_dir), str(tmp_path / "b_parsed.md"))
        seen = []

        async def on_progress(done: int, total: int) -> None:
            seen.append((done, total))

        # A 的第 2 批抛异常（非 OCR 失败——是直接 raise），模拟落库/网络故障
        original_execute = ocr.execute
        calls_in_a = {"n": 0}

        async def flaky_execute(prompt=None, image_source=None, **kwargs):
            if Path(image_source).parent == a_dir:
                calls_in_a["n"] += 1
                if calls_in_a["n"] > 2:          # 第 2 批的两张
                    raise RuntimeError("db connection lost")
            return await original_execute(prompt=prompt, image_source=image_source, **kwargs)

        ocr.execute = flaky_execute
        session = FakeSession(docs=[doc_a, doc_b])
        stats = await preannotate_project_documents(
            session, "p", "u", "t", on_progress=on_progress,
        )

        assert seen[0] == (0, 7)
        assert seen[-1] == (7, 7), "失败文档的待处理数也计入基数，最终到达 total"
        dones = [d for d, _ in seen]
        assert dones == sorted(dones), f"进度回退: {dones}"
        # A 中途出错：已提交的第 1 批 2 张仍计入 new 并已入库；B 的 3 张照常
        assert stats["new"] == 5 and stats["docs_failed"] == 1
        assert ("dA", "image_1.png", STATUS_OK) in session.inserted
        assert ("dB", "b_1.png", STATUS_OK) in session.inserted
        # A 已入库的标签进了任务内 store（子代理本次就能用上），未识别的没有
        assert ia.get_annotation_display("a.docx", "image_1.png") != ""

    async def test_cancel_stops_between_batches(self, patched, ocr, tmp_path):
        """预识别途中取消：已完成的批次照常入库，取消后不再发 OCR。"""
        await _make_project(tmp_path, [f"image_{i}.png" for i in range(1, 7)])  # 6 张，批=2
        doc = FakeDoc("d1", "bid.docx", str(tmp_path / "bid_images"), str(tmp_path / "bid_parsed.md"))
        session = FakeSession(docs=[doc])
        cancelled = {"flag": False}

        def should_cancel():
            return cancelled["flag"]

        original_execute = ocr.execute

        async def cancelling_ocr(prompt=None, image_source=None, **kwargs):
            result = await original_execute(prompt=prompt, image_source=image_source, **kwargs)
            # 第 1 批（2 张）识别完后用户取消
            if len(ocr.calls) >= 2:
                cancelled["flag"] = True
            return result

        ocr.execute = cancelling_ocr

        stats = await preannotate_project_documents(
            session, "p", "u", "t", should_cancel=should_cancel,
        )
        assert stats["cancelled"] == 1
        assert len(ocr.calls) == 2, "第 1 批 2 张照常识别，第 2 批前停止"
        assert stats["new"] == 2
        assert {name for (_d, name, _s) in session.inserted} == {"image_1.png", "image_2.png"}

    async def test_cancelled_before_start_ocrs_nothing(self, patched, ocr, tmp_path):
        await _make_project(tmp_path, ["image_1.png"])
        doc = FakeDoc("d1", "bid.docx", str(tmp_path / "bid_images"), str(tmp_path / "bid_parsed.md"))
        stats = await preannotate_project_documents(
            FakeSession(docs=[doc]), "p", "u", "t", should_cancel=lambda: True,
        )
        assert stats["cancelled"] == 1 and ocr.calls == []


# ---------------------------------------------------------------------------
# 1.5 upsert
# ---------------------------------------------------------------------------
class TestUpsert:
    async def test_existing_row_is_skipped_without_error(self, tmp_path):
        """已有行再插不抛错、计数正确：竞态时后到者的重复行被 DO NOTHING 跳过。"""
        from backend.models import DocumentImageAnnotation

        session = FakeSession(conflict_names={("d1", "image_1.png")})
        rows = [
            DocumentImageAnnotation(
                id=str(uuid.uuid4()), document_id="d1", image_name=name, status=STATUS_OK,
                provider="baidu",
            )
            for name in ("image_1.png", "image_2.png", "image_3.png")
        ]
        inserted = await ia._upsert_annotations(session, rows)
        assert inserted == 2
        assert ("d1", "image_2.png", STATUS_OK) in session.inserted
        assert ("d1", "image_1.png", STATUS_OK) not in session.inserted

    async def test_empty_list_inserts_nothing(self):
        session = FakeSession()
        assert await ia._upsert_annotations(session, []) == 0
        assert session.executed == []

    async def test_falls_back_to_plain_insert_without_unique_index(self, monkeypatch):
        """未跑迁移（无唯一索引）的环境：回退普通插入，行为与改造前一致。"""
        from backend.models import DocumentImageAnnotation

        session = FakeSession(no_unique_index=True)
        rows = [DocumentImageAnnotation(
            id=str(uuid.uuid4()), document_id="d1", image_name="image_1.png", status=STATUS_OK,
            provider="baidu",
        )]
        inserted = await ia._upsert_annotations(session, rows)
        assert inserted == 1
        assert len(session.added) == 1 and session.rollbacks == 1

    async def test_other_errors_are_reraised(self):
        from backend.models import DocumentImageAnnotation

        class _Boom(FakeSession):
            async def execute(self, stmt):
                raise RuntimeError("connection lost")

        with pytest.raises(RuntimeError, match="connection lost"):
            await ia._upsert_annotations(_Boom(), [DocumentImageAnnotation(
                id=str(uuid.uuid4()), document_id="d1", image_name="x.png", status=STATUS_OK,
                provider="baidu",
            )])


# ---------------------------------------------------------------------------
# 1.5 项目锁
# ---------------------------------------------------------------------------
class TestProjectLock:
    async def test_acquired_when_free(self):
        redis = FakeLockRedis()
        lock = ProjectPreannotateLock(redis, "p1")
        assert await lock.acquire() == "acquired"
        assert "preannotate:p1" in redis.store

    async def test_waiter_gets_lock_after_release(self):
        redis = FakeLockRedis()
        first = ProjectPreannotateLock(redis, "p1")
        assert await first.acquire() == "acquired"
        second = ProjectPreannotateLock(redis, "p1")
        assert await second.acquire() == "timeout", "锁被占且无人释放 → 等到上限超时"

    async def test_release_only_deletes_own_lock(self):
        redis = FakeLockRedis()
        first = ProjectPreannotateLock(redis, "p1")
        await first.acquire()
        stale = ProjectPreannotateLock(redis, "p1")  # 模拟先到者的锁已被 TTL 过期、被别人拿走
        redis.store["preannotate:p1"] = "other-token"
        first.release()
        assert redis.store["preannotate:p1"] == "other-token", "不得误删他人的锁"
        first.release()  # 再释放一次也无害

    async def test_unavailable_when_redis_is_none(self):
        lock = ProjectPreannotateLock(None, "p1")
        assert await lock.acquire() == "unavailable"

    async def test_redis_failure_degrades_to_unavailable(self, monkeypatch):
        redis = FakeLockRedis()
        redis.fail = True

        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)

        lock = ProjectPreannotateLock(redis, "p1", sleep=fake_sleep)
        assert await lock.acquire() == "unavailable"
        assert sleeps == []

    async def test_waiter_waits_then_succeeds_when_released(self, monkeypatch):
        """锁被占用 → 轮询等待；期间锁被释放 → 拿到锁（而不是超时）。"""
        redis = FakeLockRedis()
        holder = ProjectPreannotateLock(redis, "p1")
        await holder.acquire()
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 2:
                holder.release()   # 第 2 次轮询时先到者完成

        waiter = ProjectPreannotateLock(redis, "p1", sleep=fake_sleep)
        assert await waiter.acquire() == "acquired"
        assert len(sleeps) == 2

    async def test_timeout_does_not_fail_task(self, monkeypatch):
        monkeypatch.setattr(ia, "_LOCK_WAIT_SECONDS", 0)
        redis = FakeLockRedis()
        holder = ProjectPreannotateLock(redis, "p1")
        await holder.acquire()
        waiter = ProjectPreannotateLock(redis, "p1")
        assert await waiter.acquire() == "timeout"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
async def _make_project(root: Path, names: list[str]) -> None:
    images = root / "bid_images"
    images.mkdir(parents=True, exist_ok=True)
    for name in names:
        _make_png(images / name, (300, 200), fill_bytes=20_000)  # 大图，不会被预筛为装饰图
    (root / "bid_parsed.md").write_text("# 标题\n正文\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 4.1.2 端到端：预筛在主流程里生效，且 decorative 不会渗入工具输出 / OCR 缓存
# ---------------------------------------------------------------------------
class TestDecorativeEndToEnd:
    @pytest.fixture
    def real_hints(self, monkeypatch):
        """还原真实的 hint 加载（patched fixture 不再 patch 它，这里显式确认）。"""
        monkeypatch.setattr(ia, "_load_image_hints", ia._load_image_hints)

    async def test_decorative_skipped_and_counted(self, patched, ocr, tmp_path, real_hints):
        images = tmp_path / "bid_images"
        images.mkdir()
        _make_png(images / "image_1.png", (30, 30))                               # 小 logo
        _make_png(images / "image_97.png", (800, 1100), fill_bytes=30_000)        # 真扫描件
        (tmp_path / "bid_parsed.md").write_text(
            "![公司logo](bid_images/image_1.png)\n"
            "![陕西中信泽建设工程有限公司25(1)_25](bid_images/image_97.png)\n",
            encoding="utf-8",
        )
        doc = FakeDoc("d1", "bid.docx", str(images), str(tmp_path / "bid_parsed.md"))
        session = FakeSession(docs=[doc])

        stats = await preannotate_project_documents(session, "p", "u", "t")

        assert ocr.calls == ["image_97.png"], "装饰图不 OCR，真扫描件照常 OCR"
        assert stats["decorative"] == 1 and stats["new"] == 1
        assert ("d1", "image_1.png", STATUS_DECORATIVE) in session.inserted
        assert ("d1", "image_97.png", STATUS_OK) in session.inserted

    async def test_decorative_rows_do_not_enter_tool_output_store(self, patched, ocr, tmp_path, real_hints):
        """decorative 与 failed 都不进 store → get_section_images / doc_search 输出无标签。"""
        images = tmp_path / "bid_images"
        images.mkdir()
        _make_png(images / "image_1.png", (30, 30))
        _make_png(images / "image_2.png", (800, 1100), fill_bytes=30_000)
        _make_png(images / "image_3.png", (800, 1100), fill_bytes=30_000)
        (tmp_path / "bid_parsed.md").write_text(
            "![页眉 logo](bid_images/image_1.png)\n"
            "![image_2](bid_images/image_2.png)\n"
            "![image_3](bid_images/image_3.png)\n",
            encoding="utf-8",
        )
        doc = FakeDoc("d1", "bid.docx", str(images), str(tmp_path / "bid_parsed.md"))
        ocr.fail_names = {"image_3.png"}       # 一张 OCR 失败
        await preannotate_project_documents(FakeSession(docs=[doc]), "p", "u", "t")

        # 假 session 不真正回读 ok_rows；这里直接把库里的 ok 行喂给 _write_doc_store 验证口径
        from backend.models import DocumentImageAnnotation
        ok_rows = [DocumentImageAnnotation(id=str(uuid.uuid4()), document_id="d1", image_name=n,
                                           status=STATUS_OK, label="营业执照", summary="陕西中信泽",
                                           provider="baidu")
                   for n in ("image_1.png", "image_2.png", "image_3.png")]
        # 只把真正的 ok 行（image_2）放进 ok_rows，decorative/failed 行即使混入也不应进映射
        ok_rows = [r for r in ok_rows if r.image_name == "image_2.png"]
        session = FakeSession(docs=[doc], ok_rows={"d1": ok_rows})
        await ia._write_doc_store(session, doc)
        assert ia.get_annotation_display("bid.docx", "image_2.png") == "营业执照（陕西中信泽）"
        assert ia.get_annotation_display("bid.docx", "image_1.png") == ""
        assert ia.get_annotation_display("bid.docx", "image_3.png") == ""

    def test_ocr_cache_lookup_only_hits_status_ok(self):
        """understand_image 前置缓存（baidu_ocr._lookup_annotation_text）的过滤条件含 status=='ok'。

        这里断言其 SQL 片段确实带该过滤，防止将来有人放宽导致 decorative/failed
        行被当成 OCR 文本返回给 LLM。
        """
        import inspect
        from backend.agent.tools import baidu_ocr

        source = inspect.getsource(baidu_ocr._lookup_annotation_text)
        assert 'DocumentImageAnnotation.status == "ok"' in source


# ---------------------------------------------------------------------------
# PDF 电子签章的落图：解析时已知（旁路 JSON），预识别先入库摘要行、不再 OCR（2026-12-11）
# ---------------------------------------------------------------------------
_SEAL_SUMMARY = "PDF签章注释｜签章注释(GoldGrid:AddSeal)｜带数字签名｜压在「投标人：某某公司（盖章）」1行文字上"


def _write_seal_sidecar(md_path: Path, rows: list[dict]) -> None:
    from backend.parsers import pdf_annot_appearances as m

    m.pdf_annot_summary_path(str(md_path)).write_text(
        json.dumps({"summary": {"v": 1}, "rows": rows}), encoding="utf-8"
    )


class TestPdfAnnotRows:
    async def test_seal_crops_get_rows_and_are_not_ocred(self, patched, ocr, tmp_path):
        await _make_project(tmp_path, ["page_1_annot_1.png", "page_3_img_1.png"])
        doc = FakeDoc("d1", "bid.pdf", str(tmp_path / "bid_images"), str(tmp_path / "bid_parsed.md"))
        _write_seal_sidecar(tmp_path / "bid_parsed.md", [
            {"image_name": "page_1_annot_1.png", "summary": _SEAL_SUMMARY},
            {"image_name": "page_9_annot_1.png", "summary": "PDF签章注释｜落图已不在盘上"},
        ])
        session = FakeSession(docs=[doc])
        seen = []

        async def on_progress(done: int, total: int) -> None:
            seen.append((done, total))

        stats = await preannotate_project_documents(
            session, "p", "u", "t", rule_docs=["E001 签字盖章检查.md"], on_progress=on_progress,
        )

        assert ocr.calls == ["page_3_img_1.png"], "章的落图不再 OCR"
        assert session.inserted[0] == ("d1", "page_1_annot_1.png", STATUS_OK), "摘要行先于 OCR 入库"
        assert session.added == [], "走的是幂等 upsert，不是缺唯一索引时的回退路径"
        seal = next(r for r in session.ok_rows["d1"] if r.image_name == "page_1_annot_1.png")
        assert (seal.label, seal.summary) == (None, _SEAL_SUMMARY), "label 留空，摘要进工具输出"
        assert ia.get_annotation_display("bid.pdf", "page_1_annot_1.png") == _SEAL_SUMMARY
        assert (stats["new"], stats["cached"]) == (1, 1)
        assert seen and all(total == 1 for _, total in seen), "进度分母不含章"

    async def test_without_sidecar_nothing_changes(self, patched, ocr, tmp_path):
        """旧解析的 PDF（提取功能上线前解析的）没有旁路文件：预识别照常。"""
        await _make_project(tmp_path, ["image_1.png"])
        doc = FakeDoc("d1", "bid.pdf", str(tmp_path / "bid_images"), str(tmp_path / "bid_parsed.md"))

        stats = await preannotate_project_documents(FakeSession(docs=[doc]), "p", "u", "t")

        assert ocr.calls == ["image_1.png"] and stats["new"] == 1

    async def test_db_error_is_not_fatal(self, patched, ocr, tmp_path):
        """摘要行入库失败：回滚后预识别照常，章的落图退回 OCR。"""
        await _make_project(tmp_path, ["page_1_annot_1.png", "image_1.png"])
        doc = FakeDoc("d1", "bid.pdf", str(tmp_path / "bid_images"), str(tmp_path / "bid_parsed.md"))
        _write_seal_sidecar(tmp_path / "bid_parsed.md", [{"image_name": "page_1_annot_1.png", "summary": _SEAL_SUMMARY}])

        class _FlakySession(FakeSession):
            fail_first_insert = True

            async def execute(self, stmt):
                if self.fail_first_insert and " ".join(str(stmt).split()).startswith("INSERT INTO document_image_annotations"):
                    self.fail_first_insert = False
                    raise RuntimeError("db down")
                return await super().execute(stmt)

        session = _FlakySession(docs=[doc])
        stats = await preannotate_project_documents(session, "p", "u", "t")

        assert session.rollbacks == 1 and "error" not in stats and "skipped" not in stats
        assert sorted(ocr.calls) == ["image_1.png", "page_1_annot_1.png"]
