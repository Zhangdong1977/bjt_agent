"""合成扫描页 / 旋转扫描页整页渲染的单测（2026-12-29 生产反馈）。

用 PyMuPDF 现场合成 MRC 形态的页：整页背景层 + 只在一块可见的前景层（挂 SMask）+ 页面 /Rotate——
与生产样本（HP 一体机 + Acrobat「优化扫描页面」，A4 竖版、图层横向存储、/Rotate 270）同构。
原样抽出来是一张全白、一张全黑，哪张都不是页面显示的样子；必须按显示方向整页渲染成一张。

同时覆盖：整页图横向存储靠 /Rotate 显示成竖版的旋转扫描页、判定规则（只看版式与 XObject 的键）、
不该触发的页输出与改动前逐字节一致、开关、渲染失败兜底、备用抽图函数。
"""

import io

import fitz
import pytest
from PIL import Image, ImageDraw

from backend.parsers import markitdown_converter as m
from backend.tests.test_parsers.test_pdf_display_orientation import (
    _convert,
    _image_bytes,
    _legacy_expectation,
    _mean_brightness,
    _write,
)


# ---------------------------------------------------------------------------
# 合成 PDF
# ---------------------------------------------------------------------------


def _solid_jpeg(width: int, height: int, color: tuple) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="JPEG", quality=92)
    return buffer.getvalue()


def _add_smask(doc, layer_xref: int, size: tuple, opaque_box) -> None:
    """给 layer_xref 挂一张 8 位灰度 SMask：opaque_box 内不透明、其余透明（MRC 前景层的形态之一）。"""
    width, height = size
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rectangle(opaque_box, fill=255)
    smask_xref = doc.get_new_xref()
    doc.update_object(smask_xref, "<<>>")
    doc.update_stream(smask_xref, mask.tobytes(), new=1, compress=1)
    for key, value in (
        ("Type", "/XObject"), ("Subtype", "/Image"), ("Width", str(width)), ("Height", str(height)),
        ("ColorSpace", "/DeviceGray"), ("BitsPerComponent", "8"),
    ):
        doc.xref_set_key(smask_xref, key, value)
    doc.xref_set_key(layer_xref, "SMask", f"{smask_xref} 0 R")


def _mrc_page_doc(rotation: int = 270):
    """整页白色背景层 + 只在左上象限可见的黑色前景层（SMask），页面 /Rotate。

    未旋转时页面 400x300（横向），显示时按 rotation 转成竖向；黑块占满未旋转页面的左上象限。
    """
    doc = fitz.open()
    page = doc.new_page(width=400, height=300)
    page.insert_image(fitz.Rect(0, 0, 400, 300), stream=_solid_jpeg(800, 600, (255, 255, 255)))
    page.insert_image(fitz.Rect(0, 0, 400, 300), stream=_solid_jpeg(1000, 750, (0, 0, 0)))
    _add_smask(doc, page.get_images()[-1][0], (1000, 750), (0, 0, 500, 375))
    page.set_rotation(rotation)
    kinds = [m._pdf_instance_kind(info["transform"]) for info in page.get_image_info(xrefs=True)]
    assert kinds == ["plain", "plain"], "合成页的两层都是轴对齐、正行列式——上面的方向纠正不会管它"
    return doc


def _quadrant_brightness(image) -> tuple:
    """左上 / 右上 / 左下 / 右下四块的平均亮度。"""
    gray = image.convert("L")
    width, height = gray.size
    half_w, half_h = width // 2, height // 2
    return tuple(
        _mean_brightness(gray.crop(box))
        for box in (
            (0, 0, half_w, half_h), (half_w, 0, width, half_h),
            (0, half_h, half_w, height), (half_w, half_h, width, height),
        )
    )


def _displayed_quadrants(page) -> tuple:
    """页面实际显示的样子（渲染后量四块亮度）——落盘图必须与它一致。"""
    pixmap = page.get_pixmap(alpha=False)
    with Image.open(io.BytesIO(pixmap.tobytes("png"))) as image:
        return _quadrant_brightness(image.copy())


def _rotated_scan_doc():
    """整页扫描图横向存储、靠 /Rotate 90 显示成竖版：源图上黑下白，顺时针转 90° 后显示为左白右黑。"""
    doc = fitz.open()
    page = doc.new_page(width=600, height=400)
    page.insert_image(fitz.Rect(0, 0, 600, 400), stream=_image_bytes(1200, 800, 0, 255))
    page.set_rotation(90)
    return doc


# ---------------------------------------------------------------------------
# (a) MRC 合成页：整页渲染成一张、按显示方向
# ---------------------------------------------------------------------------


def test_composite_mrc_page_is_rendered_as_one_upright_image(tmp_path):
    pdf_path = _write(_mrc_page_doc(rotation=270), tmp_path, "mrc.pdf")
    doc = fitz.open(str(pdf_path))
    reason = m._pdf_composite_render_reason(doc[0].get_image_info(xrefs=True), doc, doc[0])
    expected = _displayed_quadrants(doc[0])
    doc.close()
    assert reason == "composite"
    # /Rotate 270：未旋转时黑块在左上，显示时转到左下
    assert expected[2] < 60 and all(other > 200 for i, other in enumerate(expected) if i != 2), expected

    result, refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == ["page_1_img_1.jpg"]            # 两层都是 JPEG → 渲染图也存 JPEG
    assert refs == ["_images/page_1_img_1.jpg"]
    assert [image.filename for image in result.images] == ["page_1_img_1.jpg"]
    with Image.open(io.BytesIO(files["page_1_img_1.jpg"])) as image:
        assert image.format == "JPEG"
        assert image.height > image.width, "按显示方向落盘：竖版"
        # 最高那层 1000px 画在 400pt 上 → zoom 2.5：400x300pt → 1000x750，旋转后 750x1000
        assert (image.width, image.height) == (750, 1000)
        quadrants = _quadrant_brightness(image)
    assert quadrants[2] < 60 and all(other > 200 for i, other in enumerate(quadrants) if i != 2), quadrants
    assert result.page_count == 1
    assert result.parse_quality["pdf_composite"] == {"rendered_pages": 1, "composite": 1}


def test_composite_page_keeps_instance_count_and_logs(tmp_path, caplog):
    """扫描件判定用的「该页有页图」证据仍按显示实例数记（2 层不能变成 1）；汇总日志按原因计数。"""
    doc = _mrc_page_doc(rotation=270)
    items, stats = m._display_oriented_page_images(doc[0], doc, 1)
    assert len(items) == 1
    assert (stats.instance_count, stats.composite, stats.composite_reason) == (2, True, "composite")
    doc.close()

    pdf_path = _write(_mrc_page_doc(rotation=270), tmp_path, "mrc.pdf")
    with caplog.at_level("INFO", logger=m.logger.name):
        m.MarkitdownConverter()._convert_pdf(pdf_path, tmp_path / "out" / "_images")
    summary = [r.getMessage() for r in caplog.records if "composite pages rendered" in r.getMessage()]
    assert len(summary) == 1 and "1 composite of 1 pages" in summary[0]


def test_composite_pages_are_still_detected_as_scanned(tmp_path):
    """连续多页无文字层的合成扫描页：扫描件判定照常成立（子代理提示「识别耗时」靠它）。"""
    doc = fitz.open()
    for _ in range(4):
        page = doc.new_page(width=400, height=300)
        page.insert_image(fitz.Rect(0, 0, 400, 300), stream=_solid_jpeg(800, 600, (255, 255, 255)))
        page.insert_image(fitz.Rect(0, 0, 400, 300), stream=_solid_jpeg(800, 600, (0, 0, 0)))
        _add_smask(doc, page.get_images()[-1][0], (800, 600), (0, 0, 300, 300))
    pdf_path = _write(doc, tmp_path, "mrc4.pdf")

    result, refs, _files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == [f"page_{n}_img_1.jpg" for n in range(1, 5)]
    assert len(refs) == 4
    assert result.scan_detection["is_scanned"] is True
    assert result.parse_quality["pdf_composite"] == {"rendered_pages": 4, "composite": 4}


# ---------------------------------------------------------------------------
# (b) 判定规则：只看版式与 XObject 的键
# ---------------------------------------------------------------------------


class _FakeDoc:
    def __init__(self, keys_by_xref: dict):
        self._keys = keys_by_xref

    def xref_get_keys(self, xref):
        return self._keys.get(xref, [])


def _info(xref: int, bbox) -> dict:
    return {
        "xref": xref, "bbox": bbox, "width": 100, "height": 100,
        "transform": (bbox[2] - bbox[0], 0.0, -0.0, bbox[3] - bbox[1], bbox[0], bbox[1]),
    }


def test_composite_reason_rules():
    """叠放的全页图层 + 任一层挂 Mask / SMask / ImageMask 才算合成页。"""
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    full = (0, 0, 400, 600)
    stencil = _FakeDoc({
        11: ["Width", "Mask"], 12: ["Width", "Height"], 13: ["SMask", "Width"],
        14: ["ImageMask"], 15: ["Width"],
    })
    assert m._pdf_composite_render_reason([_info(11, full), _info(12, full)], stencil, page) == "composite"
    assert m._pdf_composite_render_reason([_info(15, full), _info(13, full)], stencil, page) == "composite"
    assert m._pdf_composite_render_reason([_info(14, full), _info(15, full)], stencil, page) == "composite"
    # 两层都没挂遮罩：不是合成页
    assert m._pdf_composite_render_reason([_info(12, full), _info(15, full)], stencil, page) is None
    # 并排的两半页（不叠放）
    left, right = (0, 0, 200, 600), (200, 0, 400, 600)
    assert m._pdf_composite_render_reason([_info(11, left), _info(12, right)], stencil, page) is None
    # 全页背景 + 只占一角的带遮罩小图（透明 logo）
    assert m._pdf_composite_render_reason([_info(12, full), _info(11, (0, 0, 100, 100))], stencil, page) is None
    # 没有旋转的单层全页图不触发旋转扫描页规则
    assert m._pdf_composite_render_reason([_info(15, full)], stencil, page) is None
    assert m._pdf_composite_render_reason([], stencil, page) is None
    doc.close()


def test_rotated_scan_reason_rules():
    """/Rotate 非 0 + 没有文字层 + 有覆盖页面 ≥ 80% 的图才算旋转扫描页；有文字层的页不动。"""
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    page.set_rotation(90)
    full, half = (0, 0, 400, 600), (0, 0, 400, 300)
    plain = _FakeDoc({})
    assert m._pdf_composite_render_reason([_info(21, full)], plain, page) == "rotated_scan"
    assert m._pdf_composite_render_reason([_info(21, half)], plain, page) is None, "覆盖不足 80% 的图不算"
    page.insert_text(fitz.Point(60, 300), "text layer present")
    assert m._pdf_composite_render_reason([_info(21, full)], plain, page) is None, "有文字层的旋转页不是扫描页"
    doc.close()


def test_rotated_full_page_scan_is_rendered_upright(tmp_path):
    pdf_path = _write(_rotated_scan_doc(), tmp_path, "rotated-scan.pdf")
    doc = fitz.open(str(pdf_path))
    reason = m._pdf_composite_render_reason(doc[0].get_image_info(xrefs=True), doc, doc[0])
    doc.close()
    assert reason == "rotated_scan"

    result, refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == ["page_1_img_1.png"] and refs == ["_images/page_1_img_1.png"]
    with Image.open(io.BytesIO(files["page_1_img_1.png"])) as image:
        assert image.height > image.width, "显示方向：竖版"
        # 源图 1200px 画在 600pt 上 → zoom 2：600x400pt → 1200x800，旋转后 800x1200
        assert (image.width, image.height) == (800, 1200)
        left = image.convert("L").crop((0, 0, image.width // 2, image.height))
        right = image.convert("L").crop((image.width // 2, 0, image.width, image.height))
        assert _mean_brightness(left) > 200 and _mean_brightness(right) < 60
    assert result.parse_quality["pdf_composite"] == {"rendered_pages": 1, "rotated_scan": 1}


# ---------------------------------------------------------------------------
# (c) 不该触发的页：输出与改动前逐字节一致
# ---------------------------------------------------------------------------


def test_rotated_page_with_text_layer_keeps_legacy_output(tmp_path):
    doc = fitz.open()
    page = doc.new_page(width=600, height=400)
    page.insert_image(fitz.Rect(0, 0, 600, 400), stream=_solid_jpeg(1200, 800, (200, 200, 200)))
    page.insert_text(fitz.Point(60, 300), "text layer present")
    page.set_rotation(90)
    pdf_path = _write(doc, tmp_path, "rotated-text.pdf")
    expected = _legacy_expectation(pdf_path)

    result, _refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == [name for name, _ in expected]
    for name, data in expected:
        assert files[name] == data
    assert "pdf_composite" not in (result.parse_quality or {})


def test_stacked_layers_without_mask_keep_legacy_output(tmp_path):
    """两张全页图叠放但都没挂遮罩（不是 MRC 图层）：仍是普通页。"""
    doc = fitz.open()
    page = doc.new_page(width=400, height=300)
    page.insert_image(fitz.Rect(0, 0, 400, 300), stream=_solid_jpeg(800, 600, (255, 255, 255)))
    page.insert_image(fitz.Rect(0, 0, 400, 300), stream=_solid_jpeg(800, 600, (0, 0, 0)))
    pdf_path = _write(doc, tmp_path, "stacked.pdf")
    expected = _legacy_expectation(pdf_path)
    assert len(expected) == 2

    result, _refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == [name for name, _ in expected]
    for name, data in expected:
        assert files[name] == data
    assert "pdf_composite" not in (result.parse_quality or {})


def test_composite_render_switch_off_keeps_legacy_output(tmp_path, monkeypatch):
    monkeypatch.setenv("PDF_RENDER_COMPOSITE_PAGES", "0")
    pdf_path = _write(_mrc_page_doc(rotation=270), tmp_path, "mrc.pdf")
    expected = _legacy_expectation(pdf_path)
    assert len(expected) == 2

    _result, _refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == [name for name, _ in expected]
    for name, data in expected:
        assert files[name] == data


@pytest.mark.parametrize("value", ["0", "false", "no", "OFF"])
def test_composite_render_switch_values(value, monkeypatch):
    monkeypatch.setenv("PDF_RENDER_COMPOSITE_PAGES", value)
    assert m._pdf_render_composite_enabled() is False
    monkeypatch.setenv("PDF_RENDER_COMPOSITE_PAGES", "1")
    assert m._pdf_render_composite_enabled() is True
    monkeypatch.delenv("PDF_RENDER_COMPOSITE_PAGES")
    assert m._pdf_render_composite_enabled() is True


# ---------------------------------------------------------------------------
# (d) 兜底：渲染 / 判定失败退回原行为；备用抽图函数同一实现
# ---------------------------------------------------------------------------


def test_composite_render_failure_falls_back_to_legacy(tmp_path, monkeypatch, caplog):
    pdf_path = _write(_mrc_page_doc(rotation=270), tmp_path, "mrc.pdf")
    expected = _legacy_expectation(pdf_path)

    def boom(*args, **kwargs):
        raise RuntimeError("render failed")

    monkeypatch.setattr(m, "_pdf_render_page_region", boom)
    with caplog.at_level("WARNING", logger=m.logger.name):
        result, _refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert result.page_count == 1
    assert on_disk == [name for name, _ in expected]
    for name, data in expected:
        assert files[name] == data
    assert any("falling back to raw extraction" in r.getMessage() for r in caplog.records)


def test_composite_reason_failure_falls_back_to_legacy(tmp_path, monkeypatch):
    pdf_path = _write(_mrc_page_doc(rotation=270), tmp_path, "mrc.pdf")
    expected = _legacy_expectation(pdf_path)

    def boom(*args, **kwargs):
        raise RuntimeError("xref broken")

    monkeypatch.setattr(m, "_pdf_composite_render_reason", boom)
    _result, _refs, files, on_disk = _convert(pdf_path, tmp_path)

    assert on_disk == [name for name, _ in expected]
    for name, data in expected:
        assert files[name] == data


def test_extract_pdf_images_backup_function_renders_composite_pages_too(tmp_path):
    pdf_path = _write(_mrc_page_doc(rotation=270), tmp_path, "mrc.pdf")

    images = m._extract_pdf_images(pdf_path, tmp_path / "backup")

    assert [image.filename for image in images] == ["page_1_img_1.jpg"]
    with Image.open(io.BytesIO(images[0].data)) as image:
        assert image.height > image.width
