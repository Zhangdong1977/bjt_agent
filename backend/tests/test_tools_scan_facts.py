"""工具层对扫描件的「文档事实」与「截断明示」（2026-12-29 生产反馈）。

615 页扫描标书被模型当成 55 页：get_document_toc 只有 410 个「段落 N」、看不出文件多大；
search_tender_doc 命中到 100 条上限只写「找到 100 处」、不提示截断。这里锁定两处输出。
"""

import pytest

from backend.agent.tools.doc_search import DocSearchTool
from backend.agent.tools.structure_tools import (
    DocumentTocTool,
    StructureDataLoader,
    _create_shared_loaders,
    _document_facts_line,
    _virtual_section_title,
)


def _scanned_md(pages: int, images_per_page: int = 1, dirname: str = "scan_images") -> str:
    """解析器对纯扫描 PDF 的产物：每页一到两张页图引用、行间空行、没有任何文字。"""
    lines = []
    for page in range(1, pages + 1):
        for k in range(1, images_per_page + 1):
            lines.append(f"![page_{page}_img_{k}.jpg]({dirname}/page_{page}_img_{k}.jpg)")
            lines.append("")
    return "\n".join(lines)


def _loaders(tmp_path, bid_md: str, tender_md: str = "# 第一章\n\n正文文字\n"):
    (tmp_path / "bid.md").write_text(bid_md, encoding="utf-8")
    (tmp_path / "tender.md").write_text(tender_md, encoding="utf-8")
    return _create_shared_loaders([("招标文件.docx", str(tmp_path / "tender.md"))], [("扫描件.pdf", str(tmp_path / "bid.md"))])


def test_document_facts_for_scanned_pdf(tmp_path):
    loader = StructureDataLoader(tmp_path / "bid.md")
    (tmp_path / "bid.md").write_text(_scanned_md(615), encoding="utf-8")

    facts = loader.document_facts()

    assert facts == {"pages": 615, "images": 615, "text_chars": 0, "virtual_sections": True}


def test_document_facts_for_text_document_with_images(tmp_path):
    (tmp_path / "doc.md").write_text(
        "# 标题\n\n正文 100 字\n\n![image_1.png](d_images/image_1.png)\n\n![page_3_img_1.jpeg](d_images/page_3_img_1.jpeg)\n",
        encoding="utf-8",
    )
    facts = StructureDataLoader(tmp_path / "doc.md").document_facts()
    assert facts == {"pages": 3, "images": 2, "text_chars": len("# 标题正文 100 字"), "virtual_sections": False}


def test_document_facts_line_wording():
    assert _document_facts_line({"pages": 615, "images": 615, "text_chars": 0}) == (
        "📄 扫描件（没有文字层，内容全在页面图片里，须逐页识图）：共 615 页、615 张图片"
    )
    assert _document_facts_line({"pages": 12, "images": 3, "text_chars": 500}) == "📄 共 12 页、3 张图片"
    assert _document_facts_line({"pages": None, "images": 7, "text_chars": 0}) == "📄 扫描件（没有文字层，内容全在页面图片里，须逐页识图）：7 张图片"
    assert _document_facts_line({"pages": None, "images": 0, "text_chars": 300}) == ""


def test_virtual_section_title_uses_page_range():
    lines = ["", "![page_7_img_1.jpg](x/page_7_img_1.jpg)", "![page_8_img_1.jpg](x/page_8_img_1.jpg)", "", "![page_9_annot_1.png](x/page_9_annot_1.png)"]
    assert _virtual_section_title(lines, 2, 4, 3) == "第 7~8 页"
    assert _virtual_section_title(lines, 2, 2, 3) == "第 7 页"
    assert _virtual_section_title(["", "正文", ""], 2, 2, 3) == "段落 3"


@pytest.mark.asyncio
async def test_toc_for_scanned_pdf_states_pages_images_and_page_ranges(tmp_path):
    # 每页 2 张图（生产样本的层数）：每节 6 行 = 3 张图 = 1.5 页
    loaders = _loaders(tmp_path, _scanned_md(10, images_per_page=2))
    (tmp_path / "bid.md").write_text(_scanned_md(10, images_per_page=2), encoding="utf-8")

    result = await DocumentTocTool(loaders).execute(doc_type="bid", doc_name="扫描件.pdf")

    assert result.success is True
    lines = result.content.split("\n")
    assert lines[0] == "投标文件"
    assert lines[2] == "📄 扫描件（没有文字层，内容全在页面图片里，须逐页识图）：共 10 页、20 张图片"
    assert lines[3].startswith("目录结构（共 7 个章节；文档没有标题结构，按图片顺序切分成虚拟章节，标题是该节所在的页码范围）")
    body = [line for line in lines if line.startswith("* [s")]
    # 每节 3 张图（生产样本每页 2 层）：[p1,p1,p2] [p2,p3,p3] [p4,p4,p5] … 末节只剩 2 张
    assert body == [
        "* [s1] # 第 1~2 页", "* [s2] # 第 2~3 页", "* [s3] # 第 4~5 页", "* [s4] # 第 5~6 页",
        "* [s5] # 第 7~8 页", "* [s6] # 第 8~9 页", "* [s7] # 第 10 页",
    ]
    assert [s["title"] for s in result.data["sections"]] == [
        "第 1~2 页", "第 2~3 页", "第 4~5 页", "第 5~6 页", "第 7~8 页", "第 8~9 页", "第 10 页",
    ]


@pytest.mark.asyncio
async def test_toc_for_tender_document_keeps_heading_structure(tmp_path):
    loaders = _loaders(tmp_path, _scanned_md(3))

    result = await DocumentTocTool(loaders).execute(doc_type="tender", doc_name="招标文件.docx")

    lines = result.content.split("\n")
    assert "📄" not in result.content, "没有页图、页码信息的文档不写概况行"
    assert "目录结构（共 1 个章节）：" in result.content
    assert "* [s1] # 第一章" in result.content


@pytest.mark.asyncio
async def test_search_hit_cap_is_announced(tmp_path):
    (tmp_path / "bid.md").write_text(_scanned_md(300), encoding="utf-8")   # 300 行图片引用
    tool = DocSearchTool(tender_docs=[], bid_docs=[("扫描件.pdf", str(tmp_path / "bid.md"))])

    capped = await tool.execute(doc_type="bid", query="page_")
    assert capped.success is True
    assert '找到 **100** 处提到"page_"' in capped.content
    assert "⚠️ 结果已截断：单次最多返回 100 处，实际匹配更多" in capped.content
    assert "文档共 600 行、300 张图片" in capped.content
    assert "不能据此推断文档的页数或图片总数" in capped.content

    exact = await tool.execute(doc_type="bid", query="page_29")
    assert "找到 **11** 处" in exact.content and "结果已截断" not in exact.content


@pytest.mark.asyncio
async def test_search_exactly_at_cap_is_flagged_as_maybe_truncated(tmp_path):
    """恰好 100 条命中与「≥100 被截断」从结果上分不开：按可能截断处理（多说一句无害，少说一句就是 55/615 页）。"""
    (tmp_path / "bid.md").write_text(_scanned_md(100), encoding="utf-8")
    tool = DocSearchTool(tender_docs=[], bid_docs=[("扫描件.pdf", str(tmp_path / "bid.md"))])

    result = await tool.execute(doc_type="bid", query="page_")

    assert "⚠️ 结果已截断" in result.content
