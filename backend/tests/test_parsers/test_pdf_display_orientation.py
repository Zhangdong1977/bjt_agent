"""PDF 抽图按「显示方向」落盘的单测（2026-12-21 复盘 50 号 §五）。

用 PyMuPDF 现场合成 PDF（不依赖外部文件、不连库、不用 conftest 里的数据库 fixture）：
上下颠倒存储 + 负行列式矩阵绘制的图、整页切成横条且每条倒置、普通页（回归保护）、
开关关闭、同一张图显示两次 / 旋转页 / 非轴对齐 / 左右镜像等边界。

合成负行列式绘制的办法：``page.insert_image`` 后改写内容流里的 ``cm`` 矩阵。
PyMuPDF 写入的是正立的 ``a 0 0 d e f``，改成 ``a 0 0 -d e (f+d)`` 即生产样本的写法
（``w 0 0 -h x (y+h) cm``）。注意生产样本是「位图本身上下颠倒存储 + 这样绘制」，页面上
显示为正——所以合成时源图也要倒着存，页面上才是正的；落盘图必须与页面显示一致。
"""

import io
import re
from pathlib import Path

import fitz
import pytest
from PIL import Image, ImageDraw, ImageStat

from backend.parsers import markitdown_converter as m

CM_RE = re.compile(rb"(-?[\d.]+) (-?[\d.]+) (-?[\d.]+) (-?[\d.]+) (-?[\d.]+) (-?[\d.]+) cm")
MD_IMG_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")


# ---------------------------------------------------------------------------
# 合成 PDF
# ---------------------------------------------------------------------------


def _image_bytes(width: int, height: int, top: int, bottom: int, image_format: str = "PNG") -> bytes:
    """上 ``top`` 灰度、下 ``bottom`` 灰度的图：落盘方向对不对，看上下两半的明暗即可。"""
    image = Image.new("RGB", (width, height), (top, top, top))
    ImageDraw.Draw(image).rectangle((0, height // 2, width, height), fill=(bottom, bottom, bottom))
    buffer = io.BytesIO()
    image.save(buffer, format=image_format, **({"quality": 95} if image_format == "JPEG" else {}))
    return buffer.getvalue()


def _flip_content_stream_vertically(doc, page) -> None:
    """把页面内容流里每一个 ``a b c d e f cm`` 改成上下颠倒绘制（d 取负、f 加回 |d|）。"""
    for xref in page.get_contents():
        stream = doc.xref_stream(xref)

        def rewrite(match):
            a, b, c, d, e, f = (float(v) for v in match.groups())
            return b"%g %g %g %g %g %g cm" % (a, b, c, -d, e, f + d)

        doc.update_stream(xref, CM_RE.sub(rewrite, stream))


def _assert_negative_determinant(page) -> None:
    """合成的前提：页上确实有负行列式的显示实例，否则用例是空转。"""
    transforms = [info["transform"] for info in page.get_image_info(xrefs=True)]
    assert transforms, "合成页没有图片实例"
    a, b, c, d = transforms[0][:4]
    assert a * d - b * c < 0


def _single_flipped_page_doc(image_format: str = "PNG"):
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    # 位图倒着存（上黑下白）+ 负行列式绘制 → 页面上显示为上白下黑
    page.insert_image(fitz.Rect(50, 50, 350, 200), stream=_image_bytes(200, 100, 0, 255, image_format))
    _flip_content_stream_vertically(doc, page)
    _assert_negative_determinant(page)
    top, bottom = _rendered_halves(page, fitz.Rect(50, 50, 350, 200))
    assert top > 200 and bottom < 60, "合成页在页面上应显示为上白下黑"
    return doc


def _tiled_page_doc(slice_count: int = 5, flipped: bool = True):
    """整页切成上下相邻的横条：每条宽度 300pt（页宽 400 的 75%），从上到下由白到黑。

    每条自身也是上亮下暗（差 40 灰度）：这样开关关掉后能逐条判别方向，而不只是看整体。
    ``flipped=True`` 时每条位图倒着存 + 负行列式绘制（生产样本的形态），页面上显示仍是从上到下由白到黑。
    """
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    slice_height = 80
    for index in range(slice_count):
        gray = 255 - index * (255 // max(slice_count - 1, 1))
        rect = fitz.Rect(50, 60 + index * slice_height, 350, 60 + (index + 1) * slice_height)
        top, bottom = gray, max(gray - 40, 0)
        if flipped:  # 倒着存
            top, bottom = bottom, top
        page.insert_image(rect, stream=_image_bytes(600, 160, top, bottom))
    if flipped:
        _flip_content_stream_vertically(doc, page)
        _assert_negative_determinant(page)
    top, bottom = _rendered_halves(page, fitz.Rect(50, 60, 350, 60 + slice_count * slice_height))
    assert top > 180 and bottom < 80, "合成页在页面上应显示为上亮下暗"
    return doc


def _write(doc, tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    doc.save(str(path))
    doc.close()
    return path


def _convert(pdf_path: Path, tmp_path: Path):
    images_dir = tmp_path / "out" / "_images"
    result = m.MarkitdownConverter()._convert_pdf(pdf_path, images_dir)
    refs = MD_IMG_RE.findall(result.markdown_content)
    files = {item.filename: item.data for item in result.images}
    on_disk = sorted(p.name for p in images_dir.iterdir())
    return result, refs, files, on_disk


def _mean_brightness(image) -> float:
    stat = ImageStat.Stat(image.convert("L"))
    return stat.mean[0]


def _half_brightness(image) -> tuple[float, float]:
    """上半 / 下半的平均亮度（0~255）。入参是 PIL 图或图片字节。"""
    if isinstance(image, (bytes, bytearray)):
        with Image.open(io.BytesIO(image)) as opened:
            return _half_brightness(opened.copy())
    gray = image.convert("L")
    width, height = gray.size
    top = gray.crop((0, 0, width, height // 2))
    bottom = gray.crop((0, height // 2, width, height))
    return _mean_brightness(top), _mean_brightness(bottom)


def _rendered_halves(page, clip) -> tuple[float, float]:
    """页面实际显示的样子（渲染后量上下两半亮度）——落盘图必须与它一致。"""
    pixmap = page.get_pixmap(clip=fitz.Rect(clip), alpha=False)
    with Image.open(io.BytesIO(pixmap.tobytes("png"))) as image:
        return _half_brightness(image.copy())


# ---------------------------------------------------------------------------
# (a) 上下颠倒存储的图
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("image_format, expected_ext", [("PNG", "png"), ("JPEG", "jpeg")])
def test_flipped_image_is_stored_upright(tmp_path, image_format, expected_ext):
    pdf_path = _write(_single_flipped_page_doc(image_format), tmp_path, "flipped.pdf")

    result, refs, files, on_disk = _convert(pdf_path, tmp_path)

    # 源图上白下黑：落盘的图必须上亮下暗（改动前是上黑下白）
    (filename, data), = files.items()
    assert filename == f"page_1_img_1.{expected_ext}"
    assert on_disk == [filename]
    assert refs == [f"_images/{filename}"]
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == ("JPEG" if image_format == "JPEG" else "PNG")
    top, bottom = _half_brightness(data)
    assert top > 200 and bottom < 60
    assert result.page_count == 1


def test_cmyk_jpeg_source_is_flipped_correctly(tmp_path):
    """证书扫描件常见 CMYK JPEG：倒着存 + 负行列式绘制，同样要翻回页面显示的方向。"""
    source = Image.new("CMYK", (200, 100), (0, 0, 0, 0))
    ImageDraw.Draw(source).rectangle((0, 0, 200, 50), fill=(0, 0, 0, 255))  # 倒着存：上黑下白
    buffer = io.BytesIO()
    source.save(buffer, format="JPEG", quality=95)
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    page.insert_image(fitz.Rect(50, 50, 350, 200), stream=buffer.getvalue())
    _flip_content_stream_vertically(doc, page)
    pdf_path = _write(doc, tmp_path, "cmyk.pdf")

    _result, _refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == ["page_1_img_1.jpeg"]
    with Image.open(io.BytesIO(files["page_1_img_1.jpeg"])) as image:
        assert image.format == "JPEG"
        top, bottom = _half_brightness(image)
    assert top > 200 and bottom < 60


def test_flipped_image_summary_log(tmp_path, caplog):
    pdf_path = _write(_single_flipped_page_doc(), tmp_path, "flipped.pdf")

    with caplog.at_level("INFO", logger=m.logger.name):
        m.MarkitdownConverter()._convert_pdf(pdf_path, tmp_path / "out" / "_images")

    summary = [record.getMessage() for record in caplog.records if "orientation corrected" in record.getMessage()]
    assert len(summary) == 1
    assert "1 pages, 1 flipped instances" in summary[0]


def test_extract_pdf_images_backup_function_corrects_orientation_too(tmp_path):
    """备用函数与主路径共用同一实现，不能留一份只做 extract_image 的旧写法。"""
    pdf_path = _write(_single_flipped_page_doc(), tmp_path, "flipped.pdf")

    images = m._extract_pdf_images(pdf_path, tmp_path / "backup")

    assert [image.filename for image in images] == ["page_1_img_1.png"]
    top, bottom = _half_brightness(images[0].data)
    assert top > 200 and bottom < 60


# ---------------------------------------------------------------------------
# (b) 整页切 5 条、每条倒置 → 合并成 1 张正向图
# ---------------------------------------------------------------------------


def test_tiled_flipped_slices_are_merged_into_one_upright_image(tmp_path):
    pdf_path = _write(_tiled_page_doc(slice_count=5), tmp_path, "tiled.pdf")

    result, refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == ["page_1_img_1.png"]
    assert refs == ["_images/page_1_img_1.png"]
    (filename, data), = files.items()
    assert filename == "page_1_img_1.png"
    # 并集是 300x400pt：首条纯白、末条纯黑，合并图必须上亮下暗
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "PNG"
        # zoom = 600px / 300pt = 2（在 1.0~3.0 内）：并集 300x400pt → 600x800
        assert (image.width, image.height) == (600, 800)
    top, bottom = _half_brightness(data)
    assert top > 180 and bottom < 80


def test_tiled_merge_keeps_display_instance_count(tmp_path):
    """合并后扫描件判定用的「该页有页图」证据仍按显示实例数记，不能从 5 变成 1。"""
    doc = _tiled_page_doc(slice_count=5)
    page = doc[0]
    items, stats = m._display_oriented_page_images(page, doc, 1)
    assert len(items) == 1
    assert stats.instance_count == 5
    assert stats.merged is True
    assert stats.flipped == 5, "合并页里倒置存储的切片要计入「方向被纠正的实例」"
    doc.close()


def test_tiled_flipped_summary_log_counts_merged_slices(tmp_path, caplog):
    """汇总日志是复盘时找受影响文档的依据：单张翻转页 + 整页切片页的文档应记 2 页 6 个实例、1 页合并。"""
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    page.insert_image(fitz.Rect(50, 50, 350, 200), stream=_image_bytes(200, 100, 0, 255))
    _flip_content_stream_vertically(doc, page)
    page = doc.new_page(width=400, height=600)
    for index in range(5):
        gray = 255 - index * (255 // 4)
        rect = fitz.Rect(50, 60 + index * 80, 350, 60 + (index + 1) * 80)
        page.insert_image(rect, stream=_image_bytes(600, 160, max(gray - 40, 0), gray))
    _flip_content_stream_vertically(doc, page)
    pdf_path = _write(doc, tmp_path, "mixed.pdf")

    with caplog.at_level("INFO", logger=m.logger.name):
        result = m.MarkitdownConverter()._convert_pdf(pdf_path, tmp_path / "out" / "_images")

    assert [image.filename for image in result.images] == ["page_1_img_1.png", "page_2_img_1.png"]
    summary = [record.getMessage() for record in caplog.records if "orientation corrected" in record.getMessage()]
    assert len(summary) == 1
    assert "2 pages, 6 flipped instances" in summary[0]
    assert "tiled slices merged on 1 pages" in summary[0]


def _flip_first_image_matrix(doc, page) -> None:
    """混合页：只把第一张图的绘制矩阵改成上下颠倒（每次 insert_image 各写一个内容流）。"""
    xref = page.get_contents()[0]
    stream = doc.xref_stream(xref)
    match = CM_RE.search(stream)
    assert match is not None, "合成页的内容流里没有 cm"
    a, b, c, d, e, f = (float(v) for v in match.groups())
    doc.update_stream(
        xref,
        stream[: match.start()] + b"%g %g %g %g %g %g cm" % (a, b, c, -d, e, f + d) + stream[match.end():],
    )


def test_plain_instance_on_mixed_page_keeps_native_bytes(tmp_path):
    """翻转图旁边并排的普通实例（印章图）：原始位图本来就是显示方向，原样落盘——与改动前逐字节一致、
    保持原生分辨率。此前它被按最多 4 倍渲染（生产只读冒烟：994×994 的印章图成了 452×452）。"""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(fitz.Rect(90, 75, 504, 661), stream=_image_bytes(600, 800, 0, 255))
    page.insert_image(fitz.Rect(402, 432, 514, 546), stream=_image_bytes(994, 994, 90, 90))
    _flip_first_image_matrix(doc, page)
    kinds = [m._pdf_instance_kind(info["transform"]) for info in page.get_image_info(xrefs=True)]
    assert kinds == ["flip", "plain"]

    items, stats = m._display_oriented_page_images(page, doc, 1)
    legacy, _ = m._pdf_legacy_page_images(page, doc, 1)

    assert [name for name, _ in items] == ["page_1_img_1.png", "page_1_img_2.png"]
    assert (stats.instance_count, stats.flipped, stats.merged) == (2, 1, False)
    top, bottom = _half_brightness(items[0][1])
    assert top > 200 and bottom < 60, "翻转图翻回显示方向"
    with Image.open(io.BytesIO(items[1][1])) as image:
        assert image.size == (994, 994), "普通实例不能被降分辨率渲染"
    assert items[1][1] == legacy[1][1], "普通实例与改动前逐字节一致"
    doc.close()


# ---------------------------------------------------------------------------
# (c) 普通页：文件名、md 引用、图片字节与改动前完全一致
# ---------------------------------------------------------------------------


def _legacy_expectation(pdf_path: Path) -> list[tuple[str, bytes]]:
    """改动前的算法原样复刻：get_images + extract_image。"""
    expected = []
    doc = fitz.open(str(pdf_path))
    for page in doc:
        for index, img in enumerate(page.get_images()):
            base_image = doc.extract_image(img[0])
            expected.append((f"page_{page.number + 1}_img_{index + 1}.{base_image['ext']}", base_image["image"]))
    doc.close()
    return expected


@pytest.mark.parametrize("image_format", ["PNG", "JPEG"])
def test_plain_page_output_is_byte_identical_to_legacy(tmp_path, image_format):
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    page.insert_image(fitz.Rect(50, 50, 350, 200), stream=_image_bytes(200, 100, 255, 0, image_format))
    page.insert_text(fitz.Point(60, 300), "plain page text")
    pdf_path = _write(doc, tmp_path, "plain.pdf")
    expected = _legacy_expectation(pdf_path)
    assert len(expected) == 1

    result, refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == [name for name, _ in expected]
    for name, data in expected:
        assert files[name] == data  # 逐字节相同
    assert refs == [f"_images/{name}" for name, _ in expected]
    assert "plain page text" in result.markdown_content
    assert result.scan_detection["is_scanned"] is False


def test_rotated_plain_page_output_is_byte_identical_to_legacy(tmp_path):
    """get_image_info 的坐标在未旋转坐标系里：旋转页上的普通图不能被当成翻转 / 旋转实例。"""
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    page.insert_image(fitz.Rect(50, 50, 350, 200), stream=_image_bytes(200, 100, 255, 0))
    page.set_rotation(90)
    pdf_path = _write(doc, tmp_path, "rotated.pdf")
    expected = _legacy_expectation(pdf_path)

    _result, _refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == [name for name, _ in expected]
    for name, data in expected:
        assert files[name] == data


# ---------------------------------------------------------------------------
# (d) 开关关掉：逐条落盘、方向为正、不合并
# ---------------------------------------------------------------------------


def test_switch_off_extracts_slices_individually_and_upright(tmp_path, monkeypatch):
    monkeypatch.setenv("PDF_MERGE_TILED_SLICES", "0")
    pdf_path = _write(_tiled_page_doc(slice_count=5), tmp_path, "tiled.pdf")

    _result, refs, files, on_disk = _convert(pdf_path, tmp_path)

    expected = [f"page_1_img_{index}.png" for index in range(1, 6)]
    assert on_disk == expected
    assert refs == [f"_images/{name}" for name in expected]
    # 每条自身是上下颠倒存储的：落盘后每条都是上半亮、下半暗（每条原图上白下黑）
    for name in expected:
        top, bottom = _half_brightness(files[name])
        assert top > bottom, name
    # 各条从上到下由白到黑
    brightness = [sum(_half_brightness(files[name])) / 2 for name in expected]
    assert brightness == sorted(brightness, reverse=True)


@pytest.mark.parametrize("value", ["false", "no", "off", "FALSE", " Off "])
def test_switch_off_values(value):
    import os

    previous = os.environ.get("PDF_MERGE_TILED_SLICES")
    try:
        os.environ["PDF_MERGE_TILED_SLICES"] = value
        assert m._pdf_merge_tiled_slices_enabled() is False
        os.environ["PDF_MERGE_TILED_SLICES"] = "1"
        assert m._pdf_merge_tiled_slices_enabled() is True
        del os.environ["PDF_MERGE_TILED_SLICES"]
        assert m._pdf_merge_tiled_slices_enabled() is True
    finally:
        if previous is None:
            os.environ.pop("PDF_MERGE_TILED_SLICES", None)
        else:
            os.environ["PDF_MERGE_TILED_SLICES"] = previous


# ---------------------------------------------------------------------------
# (e) 边界：同一张图显示两次、无图页、判定失败、非轴对齐、镜像
# ---------------------------------------------------------------------------


def test_image_displayed_twice_on_plain_page_keeps_legacy_output(tmp_path):
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    data = _image_bytes(200, 100, 255, 0)
    page.insert_image(fitz.Rect(50, 50, 250, 150), stream=data)
    page.insert_image(fitz.Rect(50, 200, 250, 300), stream=data)
    pdf_path = _write(doc, tmp_path, "twice.pdf")
    expected = _legacy_expectation(pdf_path)

    _result, _refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == [name for name, _ in expected]
    for name, image_bytes in expected:
        assert files[name] == image_bytes


def test_page_without_images_produces_no_files(tmp_path):
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    page.insert_text(fitz.Point(60, 300), "text only")
    pdf_path = _write(doc, tmp_path, "text.pdf")

    result, refs, _files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == [] and refs == []
    assert "text only" in result.markdown_content


def test_image_info_failure_falls_back_to_legacy(tmp_path, monkeypatch):
    """get_image_info 抛异常时退回原行为：输出不变、只告警、解析不失败。"""
    pdf_path = _write(_single_flipped_page_doc(), tmp_path, "flipped.pdf")
    expected = _legacy_expectation(pdf_path)

    def boom(self, *args, **kwargs):
        raise RuntimeError("content stream broken")

    monkeypatch.setattr(fitz.Page, "get_image_info", boom)
    result, _refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert result.page_count == 1
    assert on_disk == [name for name, _ in expected]
    for name, image_bytes in expected:
        assert files[name] == image_bytes


def test_display_path_failure_falls_back_to_legacy(tmp_path, monkeypatch, caplog):
    pdf_path = _write(_tiled_page_doc(slice_count=5), tmp_path, "tiled.pdf")
    expected = _legacy_expectation(pdf_path)

    def boom(*args, **kwargs):
        raise RuntimeError("pillow exploded")

    monkeypatch.setattr(m, "_pdf_display_oriented_items", boom)
    with caplog.at_level("WARNING", logger=m.logger.name):
        _result, _refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == [name for name, _ in expected]
    for name, image_bytes in expected:
        assert files[name] == image_bytes
    assert any("falling back to raw extraction" in record.getMessage() for record in caplog.records)


def test_render_failure_for_flipped_image_falls_back_to_raw_bytes(tmp_path, monkeypatch):
    """单张图翻转与渲染都失败：退回原始字节（改动前的行为），不让解析失败。"""
    pdf_path = _write(_single_flipped_page_doc(), tmp_path, "flipped.pdf")
    expected = _legacy_expectation(pdf_path)

    def boom(*args, **kwargs):
        raise RuntimeError("render failed")

    monkeypatch.setattr(m, "_pdf_reorient_image", boom)
    monkeypatch.setattr(m, "_pdf_render_page_region", boom)
    _result, _refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == [name for name, _ in expected]
    for name, image_bytes in expected:
        assert files[name] == image_bytes


def _skewed_page_doc(a, b, c, d, e, f):
    """把正立绘制的 cm 改成给定矩阵。"""
    doc = fitz.open()
    page = doc.new_page(width=600, height=600)
    page.insert_image(fitz.Rect(50, 50, 350, 200), stream=_image_bytes(200, 100, 255, 0))
    xref = page.get_contents()[0]
    stream = CM_RE.sub(b"%g %g %g %g %g %g cm" % (a, b, c, d, e, f), doc.xref_stream(xref))
    doc.update_stream(xref, stream)
    return doc


def test_rotated_90_instance_is_rendered_in_display_orientation(tmp_path):
    # 源图宽方向（u）画到页面的竖直方向 200pt、高方向（v）画到水平方向 100pt：顺时针转 90°
    pdf_path = _write(_skewed_page_doc(0, 200, 100, 0, 250, 250), tmp_path, "rotated.pdf")
    doc = fitz.open(str(pdf_path))
    assert m._pdf_instance_kind(doc[0].get_image_info()[0]["transform"]) == "skew"
    doc.close()

    _result, refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == ["page_1_img_1.png"]
    assert refs == ["_images/page_1_img_1.png"]
    with Image.open(io.BytesIO(files["page_1_img_1.png"])) as image:
        # 原图 200x100 横向，旋转 90° 后在页面上占 100pt 宽、200pt 高；zoom = 200px / 100pt = 2
        assert image.format == "PNG"
        assert image.height > image.width
        assert (image.width, image.height) == (200, 400)


def test_horizontally_mirrored_instance_is_flipped_back(tmp_path):
    """左右镜像：源图左白右黑、负 a 绘制 → 页面显示左黑右白，落盘必须与页面显示一致。"""
    source = Image.new("RGB", (100, 50), (255, 255, 255))
    for y in range(50):
        for x in range(50, 100):
            source.putpixel((x, y), (0, 0, 0))
    buffer = io.BytesIO()
    source.save(buffer, format="PNG")
    doc = fitz.open()
    page = doc.new_page(width=600, height=600)
    page.insert_image(fitz.Rect(50, 50, 350, 200), stream=buffer.getvalue())
    xref = page.get_contents()[0]
    # a 取负：u=0 映射到 x=350、u=1 映射到 x=50，即左右镜像绘制
    doc.update_stream(xref, CM_RE.sub(b"-300 0 0 150 350 400 cm", doc.xref_stream(xref)))
    transform = page.get_image_info()[0]["transform"]
    assert m._pdf_instance_kind(transform) == "flip" and transform[0] < 0 and transform[3] > 0
    pixmap = doc[0].get_pixmap(clip=fitz.Rect(50, 50, 350, 200), alpha=False)
    with Image.open(io.BytesIO(pixmap.tobytes("png"))) as rendered:
        assert _mean_brightness(rendered.convert("L").crop((0, 0, rendered.width // 2, rendered.height))) < 60
    pdf_path = _write(doc, tmp_path, "mirror.pdf")

    _result, _refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == ["page_1_img_1.png"]
    with Image.open(io.BytesIO(files["page_1_img_1.png"])) as image:
        gray = image.convert("L")
        width, height = gray.size
        left = gray.crop((0, 0, width // 2, height))
        right = gray.crop((width // 2, 0, width, height))
        assert _mean_brightness(left) < 60
        assert _mean_brightness(right) > 200


def test_plain_stacked_full_width_slices_keep_legacy_output(tmp_path):
    """合并只发生在本就要纠正方向的页上：没有翻转的「整页切横条」仍是普通页，输出与改动前逐字节一致。"""
    pdf_path = _write(_tiled_page_doc(slice_count=5, flipped=False), tmp_path, "tiled-plain.pdf")
    expected = _legacy_expectation(pdf_path)
    assert len(expected) == 5

    _result, refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == [name for name, _ in expected]
    for name, image_bytes in expected:
        assert files[name] == image_bytes


def test_dense_tiled_slices_merge_even_below_height_ratio(tmp_path):
    """12 条首尾相接、并集只占页高 41% 的页（生产样本第 5 页的形态）同样合并成一张。"""
    doc = fitz.open()
    page = doc.new_page(width=400, height=1400)
    slice_height = 48
    for index in range(12):
        gray = 255 - index * 20
        rect = fitz.Rect(50, 100 + index * slice_height, 350, 100 + (index + 1) * slice_height)
        page.insert_image(rect, stream=_image_bytes(600, 96, max(gray - 40, 0), gray))  # 倒着存
    _flip_content_stream_vertically(doc, page)
    pdf_path = _write(doc, tmp_path, "tiled-dense.pdf")

    result, refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == ["page_1_img_1.png"] and refs == ["_images/page_1_img_1.png"]
    assert result.parse_quality is not None
    top, bottom = _half_brightness(files["page_1_img_1.png"])
    assert top > bottom + 60


def test_tiled_merge_keeps_native_resolution_and_jpeg_sources_stay_jpeg(tmp_path):
    """合并图按切片原始分辨率渲染（小字能否认出来取决于它）；源切片是 JPEG 的合并图仍存 JPEG。"""
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    for index in range(5):
        gray = 255 - index * 60
        rect = fitz.Rect(50, 60 + index * 80, 350, 60 + (index + 1) * 80)
        page.insert_image(rect, stream=_image_bytes(2400, 640, max(gray - 40, 0), gray, "JPEG"))  # 倒着存
    _flip_content_stream_vertically(doc, page)
    pdf_path = _write(doc, tmp_path, "tiled-hires.pdf")

    _result, _refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == ["page_1_img_1.jpg"]
    with Image.open(io.BytesIO(files["page_1_img_1.jpg"])) as image:
        assert image.format == "JPEG"
        # 切片 2400px 宽显示在 300pt 上 → zoom 8：并集 300x400pt → 2400x3200
        assert (image.width, image.height) == (2400, 3200)
    top, bottom = _half_brightness(files["page_1_img_1.jpg"])
    assert top > 180 and bottom < 80


def test_narrow_stacked_images_are_not_merged(tmp_path):
    """三条上下相邻但只占页宽 40% 的图不满足合并条件，仍是普通页、走原路径。"""
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    for index in range(3):
        rect = fitz.Rect(120, 60 + index * 80, 280, 60 + (index + 1) * 80)
        page.insert_image(rect, stream=_image_bytes(160, 80, 128, 128))
    pdf_path = _write(doc, tmp_path, "narrow.pdf")
    expected = _legacy_expectation(pdf_path)
    assert len(expected) == 3

    _result, _refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == [name for name, _ in expected]
    for name, image_bytes in expected:
        assert files[name] == image_bytes


def test_oversize_image_is_skipped_on_display_path(tmp_path, monkeypatch):
    pdf_path = _write(_single_flipped_page_doc(), tmp_path, "flipped.pdf")
    monkeypatch.setattr(m, "_PDF_IMAGE_MAX_BYTES", 100)

    _result, refs, _files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == [] and refs == []


def test_tiled_union_detection_rule():
    def info(x0, y0, x1, y1):
        return {"bbox": (x0, y0, x1, y1)}

    page_rect = fitz.Rect(0, 0, 400, 800)
    full = [info(50, 100 * i, 350, 100 * (i + 1)) for i in range(5)]
    assert m._pdf_tiled_slice_union(full, page_rect) == (50, 0, 350, 500)
    assert m._pdf_tiled_slice_union(full[:2], page_rect) is None  # 实例数 < 3
    narrow = [info(150, 100 * i, 350, 100 * (i + 1)) for i in range(5)]  # 宽度只有页宽 50%
    assert m._pdf_tiled_slice_union(narrow, page_rect) is None
    shifted = [info(50 + (6 if i == 2 else 0), 100 * i, 350, 100 * (i + 1)) for i in range(5)]  # x0 不一致
    assert m._pdf_tiled_slice_union(shifted, page_rect) is None
    gapped = [info(50, y, 350, y + 100) for y in (0, 100, 200, 310, 410)]  # 第三、四条间隙 10pt
    assert m._pdf_tiled_slice_union(gapped, page_rect) is None
    short = [info(50, 100 * i, 350, 100 * (i + 1)) for i in range(4)]  # 并集高度 400 / 800 = 50%
    assert m._pdf_tiled_slice_union(short, page_rect) is None
    tall_page = fitz.Rect(0, 0, 400, 1000)
    assert m._pdf_tiled_slice_union(full, tall_page) is None          # 5 条、并集 50%：不够密
    dense = [info(50, 80 * i, 350, 80 * (i + 1)) for i in range(6)]     # 6 条、并集 48%：条数够了
    assert m._pdf_tiled_slice_union(dense, tall_page) == (50, 0, 350, 480)


def test_instance_kind_ignores_negative_zero():
    assert m._pdf_instance_kind((300.0, 0.0, -0.0, 150.0, 50.0, 50.0)) == "plain"
    assert m._pdf_instance_kind((300.0, 0.0, 0.0, -150.0, 50.0, 50.0)) == "flip"
    assert m._pdf_instance_kind((-300.0, 0.0, 0.0, 150.0, 50.0, 50.0)) == "flip"
    assert m._pdf_instance_kind((-300.0, 0.0, 0.0, -150.0, 50.0, 50.0)) == "flip"
    assert m._pdf_instance_kind((0.0, 150.0, 300.0, 0.0, 50.0, 50.0)) == "skew"
    assert m._pdf_instance_kind((0.0, 0.0, 0.0, 0.0, 0.0, 0.0)) == "plain"
