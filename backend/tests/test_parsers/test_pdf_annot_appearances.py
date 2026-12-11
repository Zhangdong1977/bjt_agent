"""PDF 注释外观（电子签章 / 签名域 / 图章）提取的单测（2026-12-11，doc 46 号 §四）。

用 PyMuPDF 现搭合成 PDF（不依赖真实文件、不连库）：政采云的自定义子类型注释、国网式的
签名域、空白外观、无外观流、NoView、同一注释登记到多页、旋转 + 裁剪框偏移的页面。

判据取自踩过的坑：
- 裁剪必须落在章的真实位置上——按 /Rect（y 向上）直接裁会裁到上下镜像的地方；
  这里把章放在页面下部，镜像位置在上方且什么都没有，裁错位置得到的就是空白图；
- 渲染只改内存：/Contents 恢复原值、文字提取结果不变、磁盘文件哈希不变；
- 逐页重复的章共用一个文件；空白 / 隐藏 / 无外观的不落图、不计警告；
- 签章引用紧跟在章压住的那一行后面。
"""

import hashlib
import io
from pathlib import Path

import fitz
import pytest
from PIL import Image

from backend.parsers import pdf_annot_appearances as m
from backend.parsers.markitdown_converter import MarkitdownConverter

SIGNOFF_LINE = "投标人（盖章）：测试保安服务有限公司"
SECOND_PAGE_LINE = "投标人（盖章）：第二页"
TOP_LINE = "页面上部的正文"


# ---------------------------------------------------------------------------
# 合成 PDF
# ---------------------------------------------------------------------------


def _solid(gray: int) -> fitz.Pixmap:
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 60), 0)
    pix.clear_with(gray)
    return pix


def _image_xref(doc, pixmap) -> int:
    xref = doc.get_new_xref()
    doc.update_object(
        xref,
        "<</Type/XObject/Subtype/Image/Width %d/Height %d/ColorSpace/DeviceRGB/BitsPerComponent 8>>"
        % (pixmap.width, pixmap.height),
    )
    doc.update_stream(xref, pixmap.samples, new=1)
    return xref


def _form_xref(doc, width, height, image=None) -> int:
    """外观流：画一张位图；image 为 None 时是空外观（不可见的数字签名）。"""
    xref = doc.get_new_xref()
    if image is None:
        doc.update_object(
            xref, "<</Type/XObject/Subtype/Form/FormType 1/BBox[0 0 %g %g]/Resources<<>>>>" % (width, height)
        )
        doc.update_stream(xref, b"q Q", new=1)
    else:
        doc.update_object(
            xref,
            "<</Type/XObject/Subtype/Form/FormType 1/BBox[0 0 %g %g]"
            "/Resources<</XObject<</Im0 %d 0 R>>>>>>" % (width, height, image),
        )
        doc.update_stream(xref, ("q %g 0 0 %g 0 0 cm /Im0 Do Q" % (width, height)).encode(), new=1)
    return xref


def _append_annot_ref(doc, page, xref: int) -> None:
    kind, value = doc.xref_get_key(page.xref, "Annots")
    if kind == "null":
        doc.xref_set_key(page.xref, "Annots", "[%d 0 R]" % xref)
    elif kind == "array":
        doc.xref_set_key(page.xref, "Annots", value.rstrip().rstrip("]") + " %d 0 R]" % xref)
    else:  # 数组是间接对象
        array_xref = int(value.split()[0])
        doc.update_object(
            array_xref, doc.xref_object(array_xref).rstrip().rstrip("]") + " %d 0 R]" % xref
        )


def _add_annot(doc, page, rect_user, appearance, **kw) -> int:
    """手搭一个注释对象（/Rect 用 PDF 用户空间坐标）。"""
    xref = doc.get_new_xref()
    parts = [
        "/Type/Annot",
        "/Subtype%s" % kw.get("subtype", "/Stamp"),
        "/Rect[%s]" % " ".join("%g" % v for v in rect_user),
        "/F %d" % kw.get("flags", 4),
        "/P %d 0 R" % page.xref,
    ]
    if kw.get("field_type"):
        parts.append("/FT/%s" % kw["field_type"].lstrip("/"))
    if kw.get("mod"):
        parts.append("/M (D:%s+08'00')" % kw["mod"])
    if appearance is not None:
        parts.append("/AP<</N %d 0 R>>" % appearance)
    if kw.get("extra"):
        parts.append(kw["extra"])
    doc.update_object(xref, "<<" + "".join(parts) + ">>")
    _append_annot_ref(doc, page, xref)
    return xref


@pytest.fixture(scope="module")
def pdf_bytes() -> bytes:
    doc = fitz.open()
    # 第 1 页：落款行在页面下部（镜像位置在上方，那里只有另一行正文）
    page = doc.new_page(width=595, height=842)
    page.insert_text((100, 775), SIGNOFF_LINE, fontname="china-s", fontsize=12)
    page.insert_text((100, 100), TOP_LINE, fontname="china-s", fontsize=12)
    seal = _add_annot(
        doc, page, (100, 62, 220, 182), _form_xref(doc, 120, 120, _image_xref(doc, _solid(60))),
        subtype="/GoldGrid:AddSeal", mod="20261210172444", extra="/certSignMsg 90 0 R",
    )
    sig_value = doc.get_new_xref()
    doc.update_object(sig_value, "<</Type/Sig/ByteRange[0 100]>>")
    _add_annot(
        doc, page, (300, 62, 420, 182), _form_xref(doc, 120, 120, _image_xref(doc, _solid(120))),
        field_type="/Sig", mod="20261203174202", extra="/V %d 0 R" % sig_value,
    )
    _add_annot(doc, page, (300, 300, 420, 420), _form_xref(doc, 120, 120))  # 空白外观
    _add_annot(doc, page, (50, 300, 170, 420), None)  # 没有外观流
    _add_annot(  # NoView：不在页面上显示
        doc, page, (450, 300, 570, 420), _form_xref(doc, 120, 120, _image_xref(doc, _solid(200))),
        flags=32,
    )
    link = doc.get_new_xref()
    doc.update_object(link, "<</Type/Annot/Subtype/Link/Rect[0 0 50 50]>>")
    _append_annot_ref(doc, page, link)
    # 第 2 页：同一个注释对象再登记一次（逐页签章）
    page2 = doc.new_page(width=595, height=842)
    page2.insert_text((100, 775), SECOND_PAGE_LINE, fontname="china-s", fontsize=12)
    _append_annot_ref(doc, page2, seal)
    # 第 3 页：旋转 90° + 裁剪框偏移
    page3 = doc.new_page(width=595, height=842)
    doc.xref_set_key(page3.xref, "CropBox", "[50 100 545 800]")
    page3.set_rotation(90)
    _add_annot(doc, page3, (200, 500, 320, 620), _form_xref(doc, 120, 120, _image_xref(doc, _solid(40))))
    data = doc.tobytes()
    doc.close()
    return data


def _extract_all(data: bytes, **kwargs):
    doc = fitz.open("pdf", data)
    extractor = m.PdfAnnotExtractor(**kwargs)
    pages = []
    for number in range(doc.page_count):
        page, items = extractor.extract_page(doc, doc[number], number + 1)
        pages.append((page, items))
    return doc, extractor, pages


def _png_bytes(png: bytes) -> bytes:
    with Image.open(io.BytesIO(png)) as img:
        return img.convert("RGB").tobytes()


def _first_pixel(png: bytes) -> tuple[int, int, int]:
    raw = _png_bytes(png)
    return raw[0], raw[1], raw[2]


# ---------------------------------------------------------------------------
# 落图
# ---------------------------------------------------------------------------


def test_unknown_subtype_seal_is_extracted_with_metadata(pdf_bytes):
    doc, extractor, pages = _extract_all(pdf_bytes)
    seal = next(it for it in pages[0][1] if it.subtype == "GoldGrid:AddSeal")
    assert seal.state == m.STATE_SAVED
    assert seal.filename == "page_1_annot_1.png"
    assert seal.data and _first_pixel(seal.data) != (255, 255, 255)
    assert seal.kind == m.KIND_SEAL
    assert seal.certified is True
    assert seal.mod_time == "2026-12-10 17:24:44"
    assert seal.near_lines == [SIGNOFF_LINE]
    assert seal.position == "下部左侧"
    doc.close()


def test_crop_is_the_seal_itself_not_the_page_under_it(pdf_bytes):
    """裁剪图是纯章（位图本身的灰色），不带页面底下的正文。"""
    doc, extractor, pages = _extract_all(pdf_bytes)
    seal = next(it for it in pages[0][1] if it.subtype == "GoldGrid:AddSeal")
    raw = _png_bytes(seal.data)
    assert raw == raw[:3] * (len(raw) // 3), "纯色位图的外观渲染出来应当只有一种颜色"
    assert 40 <= raw[0] <= 80
    doc.close()


def _changed_pixel_rows(doc, page_number: int, x_range=None) -> tuple[list[int], list[int]]:
    """整页渲染（带 / 不带注释）的差异像素坐标 = 注释在渲染坐标系里的真实位置。"""
    page = doc[page_number]
    with_annots = page.get_pixmap(annots=True, alpha=False)
    without = page.get_pixmap(annots=False, alpha=False)
    samples_a, samples_b, n = with_annots.samples, without.samples, with_annots.n
    xs, ys = [], []
    for i in range(0, len(samples_a), n):
        if samples_a[i:i + 3] != samples_b[i:i + 3]:
            x = (i // n) % with_annots.width
            if x_range and not (x_range[0] <= x <= x_range[1]):
                continue
            xs.append(x)
            ys.append((i // n) // with_annots.width)
    return xs, ys


def test_crop_lands_where_the_seal_is_drawn(pdf_bytes):
    """落图区域 = 整页渲染里章实际出现的位置（按 /Rect 直接裁会得到上下镜像处的空白）。

    只看章右侧那一列的像素：同页还有签名域、MuPDF 给无外观图章合成的 DRAFT 字样（在章的左侧）。
    """
    doc = fitz.open("pdf", pdf_bytes)
    xs, ys = _changed_pixel_rows(doc, 0, x_range=(180, 210))
    extractor = m.PdfAnnotExtractor()
    _, items = extractor.extract_page(doc, doc[0], 1)
    seal = next(it for it in items if it.subtype == "GoldGrid:AddSeal")
    doc.close()
    # 章画在页面下部（y > 600），镜像位置在上方（y < 250）：裁到镜像处就是空白图
    assert xs and 655 <= min(ys) <= max(ys) <= 785
    assert seal.state == m.STATE_SAVED
    assert abs(seal.rect.y0 - min(ys)) <= 2 and abs(seal.rect.y1 - max(ys)) <= 2


def test_signature_field_is_extracted(pdf_bytes):
    doc, extractor, pages = _extract_all(pdf_bytes)
    field = next(it for it in pages[0][1] if it.field_type == "Sig")
    assert field.state == m.STATE_SAVED
    assert field.kind == m.KIND_SIGNATURE_FIELD
    assert field.certified is True
    assert field.mod_time == "2026-12-03 17:42:02"
    assert field.filename == "page_1_annot_2.png"
    doc.close()


def test_blank_hidden_and_no_appearances_are_not_saved(pdf_bytes):
    doc, extractor, pages = _extract_all(pdf_bytes)
    states = sorted(it.state for it in pages[0][1])
    assert states == [
        m.STATE_BLANK, m.STATE_HIDDEN, m.STATE_NO_AP,
        m.STATE_SAVED, m.STATE_SAVED,
    ]
    summary = extractor.summary()
    assert summary["total"] == 7
    assert (summary["saved"], summary["blank"], summary["hidden"], summary["no_ap"]) == (4, 1, 1, 1)
    assert summary["failed"] == 0 and summary["truncated"] == 0
    assert m.coverage_warnings(summary) == []
    assert all(it.filename is None for it in pages[0][1] if it.state != m.STATE_SAVED)
    doc.close()


def test_link_annotations_are_ignored(pdf_bytes):
    doc, extractor, pages = _extract_all(pdf_bytes)
    assert [it.subtype for it in pages[0][1]].count("Link") == 0
    doc.close()


def test_same_seal_registered_on_every_page_is_saved_once(pdf_bytes):
    doc, extractor, pages = _extract_all(pdf_bytes)
    again = next(it for it in pages[1][1] if it.subtype == "GoldGrid:AddSeal")
    assert again.state == m.STATE_SAVED
    assert again.data is None, "同一张图不再落第二个文件"
    assert again.filename == "page_1_annot_1.png"
    assert again.same_as_page == 1
    assert extractor.file_pages()["page_1_annot_1.png"] == [1, 2]
    assert extractor.summary()["files"] == 3
    assert len(extractor.first_item_of_file()) == 3
    doc.close()


def test_rotated_page_with_cropbox_offset_is_cropped_at_the_right_place(pdf_bytes):
    doc, extractor, pages = _extract_all(pdf_bytes)
    seal = pages[2][1][0]
    assert seal.state == m.STATE_SAVED, "旋转 + 裁剪框偏移的页面上裁到了空白"
    assert _first_pixel(seal.data)[0] < 60
    doc.close()


# ---------------------------------------------------------------------------
# 只改内存
# ---------------------------------------------------------------------------


def test_rendering_leaves_contents_text_and_disk_file_untouched(pdf_bytes, tmp_path):
    pdf_path = tmp_path / "bid.pdf"
    pdf_path.write_bytes(pdf_bytes)
    digest_before = hashlib.sha256(pdf_bytes).hexdigest()

    doc = fitz.open(pdf_path)
    contents_before = [doc.xref_get_key(p.xref, "Contents") for p in doc]
    texts_before = [p.get_text() for p in doc]
    extractor = m.PdfAnnotExtractor()
    for number in range(doc.page_count):
        page, _items = extractor.extract_page(doc, doc[number], number + 1)
        assert page.get_text() == texts_before[number]
    assert [doc.xref_get_key(p.xref, "Contents") for p in doc] == contents_before
    assert [p.get_text() for p in doc] == texts_before
    doc.close()
    assert hashlib.sha256(pdf_path.read_bytes()).hexdigest() == digest_before


def test_page_without_xref_or_real_document_is_skipped_quietly():
    """转换器的既有单测用假的页面对象（没有 xref）驱动 _convert_pdf：不能当成失败告警。"""

    class _Fake:
        pass

    extractor = m.PdfAnnotExtractor()
    page = _Fake()
    result_page, items = extractor.extract_page(_Fake(), page, 1)
    assert items == [] and result_page is page
    assert extractor.items == []
    assert extractor.summary()["total"] == 0


# ---------------------------------------------------------------------------
# 上限
# ---------------------------------------------------------------------------


def test_per_page_cap_marks_the_rest_truncated(pdf_bytes):
    """本页可渲染的有 3 个（第 3 个渲染后才知道是空白外观），只留 1 个。"""
    doc, extractor, pages = _extract_all(pdf_bytes, max_per_page=1)
    states = sorted(it.state for it in pages[0][1] if it.state in (m.STATE_SAVED, m.STATE_TRUNCATED))
    assert states == [m.STATE_SAVED, m.STATE_TRUNCATED, m.STATE_TRUNCATED]
    assert extractor.summary()["truncated"] == 2
    doc.close()


def test_document_cap_marks_later_pages_truncated_and_warns(pdf_bytes):
    doc, extractor, pages = _extract_all(pdf_bytes, max_crops=1)
    assert pages[0][1][0].state == m.STATE_SAVED
    assert all(it.state == m.STATE_TRUNCATED for it in pages[1][1] if it.subtype == "GoldGrid:AddSeal")
    summary = extractor.summary()
    assert summary["truncated"] == 2, "第 2、3 页的章都没处理"
    assert summary["unresolved_pages"] == [2, 3]
    assert m.coverage_warnings(summary) == ["pdf_annotation_appearances_not_extracted:%d" % summary["truncated"]]
    note = m.coverage_note(summary)
    assert "未能提取" in note and "不得判「未盖章 / 未签字」" in note
    doc.close()


def test_time_budget_stops_rendering(pdf_bytes):
    clock = iter([0, 0, 0, 10_000] + [10_000] * 200)
    doc, extractor, pages = _extract_all(pdf_bytes, time_budget=60, monotonic=lambda: next(clock))
    assert all(it.state == m.STATE_TRUNCATED for it in pages[1][1])
    doc.close()


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


def test_page_annotation_xrefs_reads_indirect_and_nested_arrays():
    doc = fitz.open()
    page = doc.new_page()
    a = _add_annot(doc, page, (0, 0, 10, 10), None)
    b = _add_annot(doc, page, (20, 20, 30, 30), None)
    array_xref = doc.get_new_xref()
    doc.update_object(array_xref, "[%d 0 R %d 0 R]" % (a, b))
    doc.xref_set_key(page.xref, "Annots", "%d 0 R" % array_xref)
    assert m.page_annotation_xrefs(doc, page.xref) == [a, b]
    doc.close()


def test_user_rect_to_unrotated_flips_y_against_the_raw_cropbox():
    rect = m.user_rect_to_unrotated("[100 62 220 182]", [0, 0, 595, 842])
    assert (rect.x0, rect.y0, rect.x1, rect.y1) == (100, 660, 220, 780)
    offset = m.user_rect_to_unrotated("[150 300 270 420]", [50, 100, 545, 800])
    assert (offset.x0, offset.y0, offset.x1, offset.y1) == (100, 380, 220, 500)
    assert m.user_rect_to_unrotated("[1 2 3]", [0, 0, 5, 5]) is None
    assert m.user_rect_to_unrotated("[1 2 3 4]", None) is None


def test_annot_kind_and_pdf_date():
    assert m.annot_kind("GoldGrid:AddSeal", None) == m.KIND_SEAL
    assert m.annot_kind("Stamp", None) == m.KIND_SEAL
    assert m.annot_kind("Widget", "Sig") == m.KIND_SIGNATURE_FIELD
    assert m.annot_kind("Ink", None) == "注释外观(Ink)"
    assert m._pdf_date("D:20261210172444+08'00'") == "2026-12-10 17:24:44"
    assert m._pdf_date("D:20261210") == "2026-12-10"
    assert m._pdf_date(None) is None and m._pdf_date("x") is None


def test_compress_pages():
    assert m.compress_pages([1, 2, 3, 7]) == "1–3、7"
    assert m.compress_pages([5, 5, 3]) == "3、5"
    assert m.compress_pages([4, 5]) == "4–5"
    assert m.compress_pages([]) == ""


def test_annot_row_summary_is_label_free_and_bounded(pdf_bytes):
    doc, extractor, _pages = _extract_all(pdf_bytes)
    rows = m.annot_rows(extractor)
    by_name = {row["image_name"]: row["summary"] for row in rows}
    assert by_name["page_1_annot_1.png"] == (
        "PDF签章注释｜签章注释(GoldGrid:AddSeal)｜带数字签名｜2026-12-10 17:24:44｜位于第 1–2 页"
    )
    assert all(set(row) == {"image_name", "summary"} for row in rows), "行里只有文件名和摘要，不写 label"
    assert all(len(row["summary"]) <= 200 for row in rows)
    doc.close()


def test_coverage_note_counts_every_unsaved_state():
    note = m.coverage_note({"total": 7, "saved": 4, "blank": 1, "hidden": 1, "no_ap": 1})
    assert "可见的 4 个" in note and "其余 3 个" in note
    assert m.coverage_note({"total": 0, "saved": 0}) == ""
    assert m.coverage_note(None) == ""


# ---------------------------------------------------------------------------
# 写进 Markdown
# ---------------------------------------------------------------------------


def _item(**kw):
    fields = dict(page=1, xref=1, subtype="Stamp", kind=m.KIND_SEAL, state=m.STATE_SAVED, filename="page_1_annot_1.png")
    fields.update(kw)
    return m.AnnotAppearance(**fields)


def test_seal_line_goes_right_after_the_line_it_covers():
    text = "\n".join(["第一段", SIGNOFF_LINE, "法定代表人（签字）：", "日期：2026 年 12 月 14 日"])
    line = m.insert_annot_lines(text, [_item(near_lines=[SIGNOFF_LINE], anchor_line=SIGNOFF_LINE)], "x_images")
    assert line.split("\n") == [
        "第一段",
        SIGNOFF_LINE,
        "![page_1_annot_1.png](x_images/page_1_annot_1.png) 【PDF签章注释】签章注释｜Stamp｜压在「%s」1行文字上" % SIGNOFF_LINE,
        "法定代表人（签字）：",
        "日期：2026 年 12 月 14 日",
    ]


def test_seal_without_matching_anchor_goes_to_the_end_of_the_page():
    text = "\n".join(["正文一", "正文二"])
    line = m.insert_annot_lines(text, [_item(anchor_line=None, position="中部")], "x_images")
    assert line.split("\n") == ["正文一", "正文二", "![page_1_annot_1.png](x_images/page_1_annot_1.png) 【PDF签章注释】签章注释｜Stamp｜位于页面中部"]
    assert m.insert_annot_lines("", [_item()], "x_images").startswith("![page_1_annot_1.png]")
    assert m.insert_annot_lines("正文", [], "x_images") == "正文"


def test_repeated_seal_and_row_neighbour_are_worded_differently():
    # 逐页重复的章：说明里既有「与哪一页是同一枚」，也有这一处自己压在哪行
    line = m.format_annot_line(
        [_item(page=5, same_as_page=3, near_lines=[SIGNOFF_LINE], anchor_line=SIGNOFF_LINE)], "x_images"
    )
    assert line == (
        "![page_1_annot_1.png](x_images/page_1_annot_1.png) 【PDF签章注释】同第 3 页同一枚｜签章注释｜Stamp｜压在「%s」1行文字上"
        % SIGNOFF_LINE
    )
    line = m.format_annot_line([_item(row_lines=["法定代表人（签字）："], position="下部")], "x_images")
    assert line.endswith("与「法定代表人（签字）：」同行")
    generic = m.format_annot_line([_item(kind="注释外观(Ink)", subtype="Ink")], "x_images")
    assert "【PDF注释外观】" in generic


def test_each_seal_ref_is_followed_by_its_own_note():
    """同一行上多个落图：引用与说明成对出现（2026-12-11 预发布：说明集中在行尾时，模型把章和落点对错了）。"""
    line = m.format_annot_line(
        [
            _item(page=2, filename="page_2_annot_1.png", anchor_line=None, position="下部右侧"),
            _item(page=2, filename="page_1_annot_1.png", same_as_page=1, near_lines=[SIGNOFF_LINE], anchor_line=SIGNOFF_LINE),
        ],
        "x_images",
    )
    first, second = line.split("；")
    assert first == "![page_2_annot_1.png](x_images/page_2_annot_1.png) 【PDF签章注释】签章注释｜Stamp｜位于页面下部右侧"
    assert second.startswith("![page_1_annot_1.png](x_images/page_1_annot_1.png) 【PDF签章注释】同第 1 页同一枚｜签章注释｜Stamp｜压在「")
    assert m.format_annot_line([_item(state=m.STATE_BLANK)], "x_images") == ""


def test_convert_pdf_writes_seal_images_lines_and_summary(pdf_bytes, tmp_path):
    pdf_path = tmp_path / "bid.pdf"
    pdf_path.write_bytes(pdf_bytes)
    images_dir = tmp_path / "bid_images"
    result = MarkitdownConverter().convert(pdf_path, images_dir=images_dir)

    lines = result.markdown_content.split("\n")
    assert lines[lines.index(SIGNOFF_LINE) + 1].startswith("![page_1_annot_1.png](bid_images/page_1_annot_1.png)")
    assert lines[lines.index(SECOND_PAGE_LINE) + 1].startswith("![page_1_annot_1.png](bid_images/page_1_annot_1.png)")
    assert result.markdown_content.rstrip().split("\n")[-1].startswith("> ⚠️ 解析覆盖提示：本 PDF 含 7 个注释外观")
    assert TOP_LINE in lines

    assert sorted(p.name for p in images_dir.iterdir()) == [
        "page_1_annot_1.png", "page_1_annot_2.png", "page_3_annot_1.png",
    ]
    assert {img.filename for img in result.images} == {
        "page_1_annot_1.png", "page_1_annot_2.png", "page_3_annot_1.png",
    }
    assert result.parse_quality["pdf_annots"]["saved"] == 4
    assert result.pdf_annots["summary"]["files"] == 3
    assert [row["image_name"] for row in result.pdf_annots["rows"]] == [
        "page_1_annot_1.png", "page_1_annot_2.png", "page_3_annot_1.png",
    ]


def test_pdf_without_annotations_is_unchanged(tmp_path):
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 100), "plain page", fontsize=12)
    pdf_path = tmp_path / "plain.pdf"
    doc.save(pdf_path)
    doc.close()
    result = MarkitdownConverter().convert(pdf_path, images_dir=tmp_path / "plain_images")
    assert result.markdown_content == "plain page"
    assert result.images == []
    assert result.parse_quality["pdf_annots"]["total"] == 0
    assert result.pdf_annots["rows"] == []


# ---------------------------------------------------------------------------
# 审查侧读取解析口径
# ---------------------------------------------------------------------------


def _write_sidecar(md_path: Path, summary: dict) -> None:
    import json

    m.pdf_annot_summary_path(str(md_path)).write_text(json.dumps({"summary": summary}), encoding="utf-8")


def test_summary_path_follows_the_parsed_md_name(tmp_path):
    md = tmp_path / "封面(1)_parsed.md"
    assert m.pdf_annot_summary_path(str(md)).name == "封面(1)_pdf_annots.json"
    assert m.pdf_annot_summary_path(str(tmp_path / "legacy.html")).name == "legacy_pdf_annots.json"


def test_describe_for_inventory_distinguishes_new_and_stale_parses(tmp_path):
    md = tmp_path / "bid_parsed.md"
    md.write_text("x", encoding="utf-8")
    assert m.describe_for_inventory("bid.pdf", md) == m.STALE_PARSE_NOTE
    assert m.describe_for_inventory("投标文件.PDF", str(md)) == m.STALE_PARSE_NOTE
    assert m.describe_for_inventory("bid.docx", str(md)) == ""
    assert m.load_pdf_annot_summary(str(md)) is None

    _write_sidecar(md, {"v": 1, "saved": 12, "failed": 0, "truncated": 0})
    assert m.describe_for_inventory("bid.pdf", str(md)) == "（PDF·电子签章 / 签名 12 处，已提取为图片 page_N_annot_K.png）"

    _write_sidecar(md, {"v": 1, "saved": 12, "failed": 1, "truncated": 1, "unresolved_pages": [3, 4, 9]})
    note = m.describe_for_inventory("bid.pdf", str(md))
    assert note.startswith("（PDF·电子签章 / 签名 12 处") and "另有 2 个注释外观未能提取，第 3–4、9 页的签章只能判「待确认」）" in note

    _write_sidecar(md, {"v": 1, "saved": 0, "blank": 3057})
    assert m.describe_for_inventory("bid.pdf", str(md)) == "（PDF·已检查注释外观：没有可见的签章注释）"

    _write_sidecar(md, {"v": 0, "saved": 3})
    assert m.describe_for_inventory("bid.pdf", str(md)) == m.STALE_PARSE_NOTE, "口径版本对不上按旧解析处理"
