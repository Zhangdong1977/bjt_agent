"""审查侧看得见 PDF 电子签章（2026-12-11，doc 46 号 §四）。

解析器把电子章落成 page_N_annot_K.png 之后，审查侧要保证三件事：
- 搜索命中落款行时带上同页的章（搜索工具只往上下各找 3 行）；
- 同一枚章逐页出现时，图片清单 / 全文模式只列一次，不把几百条重复引用塞给模型；
- 图片预识别给章的落图直接入库解析时写下的摘要（旁路 JSON），不再逐张 OCR；
- 旧解析的 PDF（提取功能上线前解析的）在文档清单里被标出来，提示词规定这种情况下
  看不到签章图片只能判「无法确认」——不得再成批误报「未加盖公章」。
"""

import io
import json
from types import SimpleNamespace

import pytest
from PIL import Image

from backend.agent.prompt import SYSTEM_PROMPT_WITH_RULE
from backend.agent.tools.doc_search import DocSearchTool
from backend.agent.tools.structure_tools import SectionImagesTool, _create_shared_loaders
from backend.parsers import pdf_annot_appearances as m
from backend.services.image_annotation import clear_annotation_store, set_doc_annotations

DOC = "投标文件.pdf"
SEAL_PATH = "投标文件_images/page_1_annot_1.png"
SEAL_REF = f"![page_1_annot_1.png]({SEAL_PATH})"
SEAL_SUMMARY = "PDF签章注释｜签章注释(GoldGrid:AddSeal)｜带数字签名｜位于第 1–3 页"
SIGNOFF = "投标人名称（盖章）：某某保安服务有限公司"


@pytest.fixture(autouse=True)
def _clean_annotation_store():
    clear_annotation_store()
    yield
    clear_annotation_store()


# ---------------------------------------------------------------------------
# 搜索：落款行的结果带上章
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_on_the_signoff_line_brings_the_seal_and_its_label(tmp_path):
    md = tmp_path / "bid_parsed.md"
    md.write_text(
        "\n".join([
            "一、承诺函",
            "我方郑重承诺……",
            SIGNOFF,
            f"{SEAL_REF} 【PDF签章注释】签章注释｜GoldGrid:AddSeal｜压在「{SIGNOFF}」1行文字上",
            "日期：2026 年 12 月 14 日",
        ]) + "\n",
        encoding="utf-8",
    )
    tool = DocSearchTool(tender_docs=[], bid_docs=[(DOC, str(md))])
    set_doc_annotations(DOC, {"page_1_annot_1.png": SEAL_SUMMARY})

    result = await tool.execute(doc_type="bid", query="投标人名称", doc_name=DOC)

    assert result.success is True
    refs = result.data["citations"][0]["image_refs"]
    assert [ref["path"] for ref in refs] == [SEAL_PATH]
    assert refs[0]["nearby_line_number"] == 4
    assert f"{SEAL_PATH}（说明: page_1_annot_1.png） 〔{SEAL_SUMMARY}〕" in result.content


def test_full_content_lists_a_repeated_seal_once(tmp_path):
    tool = DocSearchTool(tender_docs=[], bid_docs=[])
    page = f"{SEAL_REF} 【PDF签章注释】同第 1 页同一枚（签章注释）"
    refs = tool._extract_image_refs("\n".join([f"第 {i} 页正文\n{page}" for i in range(1, 6)]))

    assert len(refs) == 1
    assert refs[0]["path"] == SEAL_PATH and refs[0]["repeat_count"] == 5
    # 普通图片的重复引用不受影响
    assert len(tool._extract_image_refs("![a.png](x/a.png)\n![a.png](x/a.png)")) == 2


# ---------------------------------------------------------------------------
# 图片清单：逐页重复的章只列一次
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_section_images_lists_a_repeated_seal_once_with_its_occurrences(tmp_path):
    md = tmp_path / "bid_parsed.md"
    md.write_text(
        "\n".join([
            "# 第一章 承诺函",
            "",
            "第一页正文",
            SEAL_REF,
            "第二页正文",
            SEAL_REF,
            "第三页正文",
            SEAL_REF,
            "营业执照扫描件",
            "![page_3_img_1.jpeg](投标文件_images/page_3_img_1.jpeg)",
        ]) + "\n",
        encoding="utf-8",
    )
    loaders = _create_shared_loaders(tender_docs=[(DOC, str(md))], bid_docs=[])
    tool = SectionImagesTool(loaders)
    set_doc_annotations(DOC, {"page_1_annot_1.png": SEAL_SUMMARY})

    result = await tool.execute(doc_type="tender", section_id="s1", doc_name=DOC)

    assert result.success is True
    lines = result.content.split("\n")
    seal_entries = [line for line in lines if "page_1_annot_1.png" in line and line.strip().startswith("*")]
    assert seal_entries == [f"  * [img_1] page_1_annot_1.png — {SEAL_SUMMARY}"]
    assert "（page_1_annot_1.png 在本节共出现 3 次" in result.content
    assert "page_3_img_1.jpeg" in result.content
    # 结构化数据仍是全部出现（别处的逻辑依赖完整清单）
    assert [img["filename"] for img in result.data["images"]] == [
        "page_1_annot_1.png", "page_1_annot_1.png", "page_1_annot_1.png", "page_3_img_1.jpeg",
    ]


# ---------------------------------------------------------------------------
# 提示词与文档清单
# ---------------------------------------------------------------------------


def test_system_prompt_explains_pdf_seals_and_the_stale_parse_guard():
    assert "PDF 电子签章的形态" in SYSTEM_PROMPT_WITH_RULE
    assert "page_N_annot_K.png" in SYSTEM_PROMPT_WITH_RULE
    assert "只能判\"无法确认（解析结果不含 PDF 注释外观）\"" in SYSTEM_PROMPT_WITH_RULE
    assert "不得判\"未加盖 / 未签字\"" in SYSTEM_PROMPT_WITH_RULE


def test_review_agent_inventory_marks_stale_and_fresh_pdf_parses(tmp_path):
    import json

    from backend.agent.bid_review_agent import BidReviewAgent

    stale = tmp_path / "tender_parsed.md"
    stale.write_text("招标文件正文", encoding="utf-8")
    fresh = tmp_path / "bid_parsed.md"
    fresh.write_text("投标文件正文", encoding="utf-8")
    m.pdf_annot_summary_path(str(fresh)).write_text(
        json.dumps({"summary": {"v": 1, "saved": 36, "failed": 0, "truncated": 0}}), encoding="utf-8"
    )
    docx = tmp_path / "annex_parsed.md"
    docx.write_text("附件正文", encoding="utf-8")

    agent = SimpleNamespace(
        tender_docs=[("招标文件.pdf", str(stale))],
        bid_docs=[("投标文件.pdf", str(fresh)), ("附件.docx", str(docx))],
        rule_doc_path="docs/rules/E001 签字盖章检查.md",
        task_has_e001=True,
        _render_experience_guidance=lambda skills: "",
    )

    prompt = BidReviewAgent._build_system_prompt(agent, "规则内容")

    assert f"  1. 招标文件.pdf{m.STALE_PARSE_NOTE}" in prompt
    assert "  1. 投标文件.pdf（PDF·电子签章 / 签名 36 处，已提取为图片 page_N_annot_K.png）" in prompt
    assert "\n  2. 附件.docx\n" in prompt, "DOCX 没有注释外观，不加说明"


# ---------------------------------------------------------------------------
# 图片预识别：签章摘要行入库
# ---------------------------------------------------------------------------


def _write_seal_sidecar(md_path, rows):
    m.pdf_annot_summary_path(str(md_path)).write_text(
        json.dumps({"summary": {"v": 1, "saved": len(rows)}, "rows": rows}), encoding="utf-8"
    )


def test_pdf_annot_rows_take_only_crops_still_on_disk_and_leave_label_empty(tmp_path):
    from backend.services import image_annotation as ia

    images = tmp_path / "bid_images"
    images.mkdir()
    (images / "page_1_annot_1.png").write_bytes(b"\x89PNG")
    md = tmp_path / "bid_parsed.md"
    md.write_text("正文", encoding="utf-8")
    _write_seal_sidecar(md, [
        {"image_name": "page_1_annot_1.png", "summary": SEAL_SUMMARY},
        {"image_name": "page_5_annot_2.png", "summary": "PDF签章注释｜落图已被清掉"},
        {"image_name": "page_6_annot_1.png", "summary": ""},
    ])
    doc = SimpleNamespace(id="doc-1", parsed_markdown_path=str(md), parsed_images_dir=str(images))

    rows = ia._pdf_annot_rows(doc)

    assert [(r.image_name, r.label, r.summary) for r in rows] == [("page_1_annot_1.png", None, SEAL_SUMMARY)]
    assert (rows[0].document_id, rows[0].provider, rows[0].status, rows[0].ocr_text) == (
        "doc-1", "pdf-annot", "ok", None,
    ), "不写 label：图片取证门禁把有标签的图当作已核对；不写 ocr_text：E001 仍要真调 understand_image 看章面"
    # 旧解析（没有旁路文件）与 docx：什么都不写
    m.pdf_annot_summary_path(str(md)).unlink()
    assert ia._pdf_annot_rows(doc) == []
    assert ia._pdf_annot_rows(SimpleNamespace(id="doc-2", parsed_markdown_path=None, parsed_images_dir=None)) == []


@pytest.mark.asyncio
async def test_upsert_pdf_annot_rows_with_a_real_async_session(tmp_path, monkeypatch):
    """2026-12-11 预发布抓到的缺陷：在解析任务里把 ``inspect(document).session``（同步 Session 代理）
    当 AsyncSession 用，``await session.execute`` 抛 MissingGreenlet、回滚也失败，整篇解析落成 failed。
    这里用真实 AsyncSession 走一遍：行要落库、幂等，出错回滚之后文档对象的属性要还能读。"""
    import uuid
    from sqlalchemy import delete, select

    from backend.models import Document, DocumentImageAnnotation, Project, User, usage_session_factory
    from backend.services import image_annotation as ia

    # 会话工厂取 NullPool 的那个：池化引擎的连接绑在已关闭的事件循环上，pytest 每个测试换循环会报
    # Event loop is closed（见 models/base.py 的说明）
    images = tmp_path / "bid_images"
    images.mkdir()
    (images / "page_1_annot_1.png").write_bytes(b"\x89PNG")
    md = tmp_path / "bid_parsed.md"
    md.write_text("正文", encoding="utf-8")
    _write_seal_sidecar(md, [{"image_name": "page_1_annot_1.png", "summary": SEAL_SUMMARY}])

    async with usage_session_factory() as session:
        user = User(
            username=f"test_pdfannot_{uuid.uuid4().hex[:8]}",
            email=f"test_pdfannot_{uuid.uuid4().hex[:8]}@example.com",
            password_hash="not-a-login",
        )
        session.add(user)
        await session.flush()
        project = Project(user_id=user.id, name="pdf-annot-rows 测试", project_type="review")
        session.add(project)
        await session.flush()
        document_id = str(uuid.uuid4())
        session.add(Document(
            id=document_id, project_id=project.id, doc_type="bid", original_filename="投标文件.pdf",
            file_path=str(tmp_path / "投标文件.pdf"), status="parsed",
            parsed_markdown_path=str(md), parsed_images_dir=str(images),
        ))
        await session.commit()
        user_id = user.id
    try:
        async with usage_session_factory() as session:
            document = (await session.execute(select(Document).where(Document.id == document_id))).scalar_one()

            assert await ia._upsert_pdf_annot_rows(session, [document]) == 1

            rows = (await session.execute(
                select(DocumentImageAnnotation).where(DocumentImageAnnotation.document_id == document_id)
            )).scalars().all()
            assert [(r.image_name, r.label, r.summary, r.provider, r.status) for r in rows] == [
                ("page_1_annot_1.png", None, SEAL_SUMMARY, "pdf-annot", "ok"),
            ]
            # 已有行：幂等 upsert 不重复、不报错
            assert await ia._upsert_pdf_annot_rows(session, [document]) == 0

            async def boom(_session, _rows):
                raise RuntimeError("db down")

            monkeypatch.setattr(ia, "_upsert_annotations", boom)
            assert await ia._upsert_pdf_annot_rows(session, [document]) == 0
            # rollback 会让会话里的对象过期：不刷新的话这里读属性就是 MissingGreenlet
            assert document.parsed_images_dir == str(images) and document.status == "parsed"
    finally:
        async with usage_session_factory() as session:
            await session.execute(delete(DocumentImageAnnotation).where(DocumentImageAnnotation.document_id == document_id))
            await session.execute(delete(Document).where(Document.id == document_id))
            await session.execute(delete(Project).where(Project.user_id == user_id))
            await session.execute(delete(User).where(User.id == user_id))
            await session.commit()


@pytest.mark.asyncio
async def test_save_parsed_content_keeps_the_parse_transaction_usable(tmp_path, monkeypatch):
    """保存步骤跑在解析任务的工作单元中间（真实 AsyncSession）：它只改 document 属性、不做 session IO，
    之后调用方的 flush / commit 必须照常可用（2026-12-11：在这里做 session IO 曾让解析落成 failed）。"""
    import uuid

    from sqlalchemy import delete, select

    from backend.models import Document, Project, User, usage_session_factory
    from backend.tasks import document_parser as dp

    # 会话工厂同样取 NullPool 的那个（原因见上一个测试）
    pdf = tmp_path / "投标文件.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    images_dir = tmp_path / "投标文件_images"
    images_dir.mkdir()
    crop = io.BytesIO()
    Image.new("RGB", (60, 60), (200, 10, 10)).save(crop, format="PNG")
    (images_dir / "page_1_annot_1.png").write_bytes(crop.getvalue())
    summary = {"v": 1, "total": 2, "saved": 2, "failed": 0, "truncated": 0}
    parsed = {
        "text": "正文\n![page_1_annot_1.png](投标文件_images/page_1_annot_1.png) 【PDF签章注释】签名域",
        "images": [{"filename": "page_1_annot_1.png", "data": crop.getvalue()}],
        "page_count": 1,
        "parse_quality": {"pdf_annots": summary},
        "warnings": [],
        "pdf_annots": {
            "summary": summary, "items": [], "rows": [{"image_name": "page_1_annot_1.png", "summary": SEAL_SUMMARY}],
        },
    }
    async with usage_session_factory() as session:
        user = User(
            username=f"test_pdfannot_{uuid.uuid4().hex[:8]}",
            email=f"test_pdfannot_{uuid.uuid4().hex[:8]}@example.com",
            password_hash="not-a-login",
        )
        session.add(user)
        await session.flush()
        project = Project(user_id=user.id, name="pdf-annot-save 测试", project_type="review")
        session.add(project)
        await session.flush()
        document_id = str(uuid.uuid4())
        session.add(Document(
            id=document_id, project_id=project.id, doc_type="bid", original_filename="投标文件.pdf",
            file_path=str(pdf), status="parsing",
        ))
        await session.commit()
        user_id = user.id
    monkeypatch.setattr(dp, "_publish_parse_progress", lambda *args, **kwargs: None)
    try:
        async with usage_session_factory() as session:
            document = (await session.execute(select(Document).where(Document.id == document_id))).scalar_one()
            result = await dp._save_parsed_content(pdf, parsed, document, None, document_id)
            # 解析任务在 _save_parsed_content 之后做的事
            await session.flush()
            await session.commit()

        assert result["status"] == "success"
        assert m.load_pdf_annot_sidecar(str(tmp_path / "投标文件_parsed.md"))["rows"] == parsed["pdf_annots"]["rows"]
        async with usage_session_factory() as session:
            status, metadata, coverage = (await session.execute(
                select(Document.status, Document.source_metadata, Document.coverage_summary)
                .where(Document.id == document_id)
            )).one()
        assert status == "parsed"
        assert metadata["parse_quality"]["pdf_annots"]["saved"] == 2
        assert coverage["warnings"] == [], "全部抽到的 PDF 不带 coverage 警告；落图照常参与图片哈希"
        assert coverage["image_count"] == 1
    finally:
        async with usage_session_factory() as session:
            await session.execute(delete(Document).where(Document.id == document_id))
            await session.execute(delete(Project).where(Project.user_id == user_id))
            await session.execute(delete(User).where(User.id == user_id))
            await session.commit()


@pytest.mark.asyncio
async def test_parse_pdf_passes_annotation_summary_through(monkeypatch, tmp_path):
    from backend.parsers.markitdown_converter import ConversionResult
    from backend.tasks import document_parser as dp

    summary = {"v": 1, "total": 5, "saved": 3, "failed": 2, "truncated": 0, "unresolved_pages": [3]}
    conversion = ConversionResult(
        markdown_content="正文",
        images=[],
        page_count=1,
        parse_quality={"pdf_annots": summary},
        pdf_annots={
            "summary": summary,
            "items": [],
            "rows": [{"image_name": "page_1_annot_1.png", "summary": SEAL_SUMMARY}],
        },
    )

    class _Converter:
        def convert(self, *_args, **_kwargs):
            return conversion

    monkeypatch.setattr("backend.parsers.markitdown_converter.MarkitdownConverter", _Converter)
    pdf_path = tmp_path / "bid.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")

    data = await dp._parse_pdf_with_markitdown(pdf_path, "doc-1")

    assert data["warnings"] == ["pdf_annotation_appearances_not_extracted:2"], "没抽全的进 coverage 警告"
    assert data["parse_quality"] == {"pdf_annots": summary}
    assert data["pdf_annots"]["rows"] == [{"image_name": "page_1_annot_1.png", "summary": SEAL_SUMMARY}]
    assert data["scan_detection"] is None
