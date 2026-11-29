"""扫描件 PDF 检测的纯单测（2026-11-28 复盘 §6.3）。

纯单测：不读真实 PDF、不连库。检测函数本身零 I/O，直接喂逐页标志；再补一个转换器层的
集成测试——用 monkeypatch 造一个假 fitz 文档，验证 _convert_pdf 把判定结果带出来。
"""

import pytest

from backend.parsers.scan_detection import (
    SCAN_MIN_RATIO,
    SCAN_MIN_RUN,
    ScanDetection,
    detect_scanned_pdf,
    page_flags_from_lengths,
    scanned_pdf_keys,
)

T, F = True, False
# 页标志：(有文本层, 有页图)


def _flags(*specs):
    return list(specs)


# ---------------------------------------------------------------------------
# 判定为扫描件
# ---------------------------------------------------------------------------


def test_all_pages_image_without_text_is_scanned():
    detection = detect_scanned_pdf(_flags(*([(F, T)] * 10)))
    assert detection.is_scanned is True
    assert detection.total_pages == 10
    assert detection.no_text_pages == 10
    assert detection.no_text_pages_with_image == 10
    assert detection.longest_no_text_run == 10


def test_exactly_min_run_is_enough_when_all_pages():
    detection = detect_scanned_pdf(_flags((F, T), (F, T), (F, T)))
    assert detection.is_scanned is True


def test_min_run_default_is_at_least_three():
    assert SCAN_MIN_RUN >= 3


# ---------------------------------------------------------------------------
# 不判定为扫描件
# ---------------------------------------------------------------------------


def test_normal_text_pdf_is_not_scanned():
    detection = detect_scanned_pdf(_flags(*([(T, F)] * 50)))
    assert detection.is_scanned is False
    assert detection.no_text_pages == 0
    assert detection.longest_no_text_run == 0


def test_text_pdf_with_illustrations_is_not_scanned():
    """正文 PDF 里每页都有插图：有文本层就不算扫描页。"""
    detection = detect_scanned_pdf(_flags(*([(T, T)] * 20)))
    assert detection.is_scanned is False


def test_run_shorter_than_min_run_is_not_scanned():
    """只有 2 页连续无文本（封面整页图 + 一页插图）——偶发，不算。"""
    detection = detect_scanned_pdf(_flags((F, T), (F, T), (T, F), (T, F), (T, F)))
    assert detection.longest_no_text_run == 2
    assert detection.is_scanned is False


def test_mixed_mostly_text_is_not_scanned():
    """前 4 页扫描件 + 后面 20 页正文：连续游程够长，但无文本页不占多数。"""
    flags = _flags(*([(F, T)] * 4), *([(T, F)] * 20))
    detection = detect_scanned_pdf(flags)
    assert detection.longest_no_text_run == 4
    assert detection.no_text_pages == 4
    assert detection.total_pages == 24
    assert detection.is_scanned is False


def test_run_broken_by_text_pages_resets():
    """无文本页被文本页隔开，游程要重新计——不能把两段拼起来。"""
    flags = _flags((F, T), (F, T), (T, F), (F, T), (F, T), (T, F))
    detection = detect_scanned_pdf(flags)
    assert detection.longest_no_text_run == 2
    assert detection.no_text_pages == 4
    assert detection.is_scanned is False


def test_blank_pages_without_images_are_not_scan_evidence():
    """整份都是无文本也无图的空白页：不是"扫描件"，不能提示用户。"""
    detection = detect_scanned_pdf(_flags(*([(F, F)] * 30)))
    assert detection.no_text_pages == 30
    assert detection.no_text_pages_with_image == 0
    assert detection.is_scanned is False


def test_majority_no_text_but_no_image_evidence_is_not_scanned():
    """无文本页占多数且连续够长，但其中没有一页带图——只可能是空白/损坏，不算扫描件。"""
    flags = _flags(*([(F, F)] * 6), (T, F))
    detection = detect_scanned_pdf(flags)
    assert detection.longest_no_text_run == 6
    assert detection.is_scanned is False


def test_empty_document_is_not_scanned_and_does_not_divide_by_zero():
    detection = detect_scanned_pdf([])
    assert detection == ScanDetection(0, 0, 0, 0, False)
    assert detection.is_scanned is False


# ---------------------------------------------------------------------------
# 性质测试：随机形状下，判定只依赖游程 / 比例 / 图片证据三条规则
# ---------------------------------------------------------------------------


def _reference(flags, min_run, min_ratio):
    """与实现无关的朴素参照：把游程显式切开再判。"""
    total = len(flags)
    if total == 0:
        return False
    no_text = [i for i, (has_text, _) in enumerate(flags) if not has_text]
    if not any(flags[i][1] for i in no_text):
        return False
    runs, cur = [], 0
    for has_text, _ in flags:
        cur = 0 if has_text else cur + 1
        runs.append(cur)
    return max(runs) >= min_run and len(no_text) / total > min_ratio


@pytest.mark.parametrize("seed", range(40))
def test_random_shapes_match_reference_and_invariants(seed):
    import random

    rng = random.Random(seed)
    n = rng.randint(1, 40)
    # 造三种偏好：偏文本 / 偏扫描 / 纯混合，保证各分支都被随机覆盖到
    bias = rng.choice([0.1, 0.5, 0.9])
    flags = [(rng.random() >= bias, rng.random() >= 0.3) for _ in range(n)]
    min_run = rng.randint(1, 5)
    min_ratio = rng.choice([0.3, 0.5, 0.7])

    detection = detect_scanned_pdf(flags, min_run=min_run, min_ratio=min_ratio)

    assert detection.total_pages == n
    assert detection.no_text_pages == sum(1 for has_text, _ in flags if not has_text)
    assert detection.no_text_pages_with_image == sum(
        1 for has_text, has_image in flags if not has_text and has_image
    )
    assert 0 <= detection.longest_no_text_run <= detection.no_text_pages <= n
    assert detection.is_scanned == _reference(flags, min_run, min_ratio)
    # 扫描件必须同时满足三条——任一不满足就不该判扫描件
    if detection.is_scanned:
        assert detection.no_text_pages_with_image > 0
        assert detection.longest_no_text_run >= min_run
        assert detection.no_text_pages / n > min_ratio


@pytest.mark.parametrize("seed", range(20))
def test_adding_text_pages_cannot_turn_document_into_scanned(seed):
    import random

    rng = random.Random(1000 + seed)
    flags = [(rng.random() >= 0.9, rng.random() >= 0.2) for _ in range(rng.randint(3, 20))]
    before = detect_scanned_pdf(flags)
    padded = flags + [(T, F)] * 30  # 追加足够多正文页
    after = detect_scanned_pdf(padded)
    if not before.is_scanned:
        assert not after.is_scanned  # 原本不是，加正文页后更不可能是
    assert after.is_scanned is False  # 追加 30 页正文后比例必然不过半
    assert after.longest_no_text_run == before.longest_no_text_run  # 游程不被后面影响


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------


def test_page_flags_from_lengths_matches_stripped_semantics():
    assert page_flags_from_lengths([0, 12, 3], [1, 0, 2]) == [(F, T), (T, F), (T, T)]


def test_page_flags_rejects_mismatched_lengths():
    with pytest.raises(ValueError):
        page_flags_from_lengths([0, 1], [1])


def test_scanned_pdf_keys_are_always_present_when_detection_exists():
    """非扫描件也写键（is_scanned=false）：让"老文档没这个键"与"判为非扫描件"可区分。"""
    keys = scanned_pdf_keys(detect_scanned_pdf([(T, F)]))
    assert keys == {"no_text_layer_pages": 0, "is_scanned": False}
    scanned = scanned_pdf_keys(detect_scanned_pdf([(F, T)] * 5))
    assert scanned == {"no_text_layer_pages": 5, "is_scanned": True}


def test_scanned_pdf_keys_empty_when_no_detection():
    """非 PDF（docx/xlsx/图片）没有检测——不写键，coverage_summary 保持原样。"""
    assert scanned_pdf_keys(None) == {}


def test_scanned_pdf_keys_accepts_dataclass():
    assert scanned_pdf_keys(detect_scanned_pdf([(F, T)] * 3)) == {
        "no_text_layer_pages": 3,
        "is_scanned": True,
    }
    assert scanned_pdf_keys(detect_scanned_pdf([(T, F)] * 3)) == {
        "no_text_layer_pages": 0,
        "is_scanned": False,
    }


def test_scanned_pdf_keys_dict_form_matches_dataclass():
    """to_dict() 形态与 dataclass 形态给出同样的两个键（随机形状：逐页标志随机生成）。"""
    import random

    rng = random.Random(20261129)
    for _ in range(200):
        n = rng.randint(0, 40)
        flags = [(rng.random() < 0.4, rng.random() < 0.8) for _ in range(n)]
        detection = detect_scanned_pdf(flags)
        assert scanned_pdf_keys(detection.to_dict()) == scanned_pdf_keys(detection)
        assert scanned_pdf_keys(detection)["no_text_layer_pages"] == sum(1 for t, _i in flags if not t)


def test_scanned_pdf_keys_consumes_converter_output(monkeypatch, tmp_path):
    """衔接用例（2026-11-29 预发布事故）：解析任务把 ConversionResult.scan_detection 原样交给
    scanned_pdf_keys。转换器交出的是 dict——这段契约此前没有任何用例覆盖，所有 PDF 解析在保存阶段失败。"""
    scanned, _doc = _convert_with_fake_fitz(monkeypatch, tmp_path, [_FakePage("   \n", 1) for _ in range(8)])
    assert isinstance(scanned.scan_detection, dict)
    assert scanned_pdf_keys(scanned.scan_detection) == {"no_text_layer_pages": 8, "is_scanned": True}

    text, _doc = _convert_with_fake_fitz(monkeypatch, tmp_path, [_FakePage("第一章 总则\n第一条 …", 0) for _ in range(8)])
    assert scanned_pdf_keys(text.scan_detection) == {"no_text_layer_pages": 0, "is_scanned": False}


def test_detection_to_dict_is_json_scalars_only():
    data = detect_scanned_pdf([(F, T)] * 3).to_dict()
    assert data == {
        "total_pages": 3,
        "no_text_pages": 3,
        "no_text_pages_with_image": 3,
        "longest_no_text_run": 3,
        "is_scanned": True,
    }
    # 全是标量：JSONB 列与 JSON 响应都能直接放
    assert all(isinstance(v, (int, bool)) for v in data.values())


# ---------------------------------------------------------------------------
# 转换器层：_convert_pdf 把判定带进 ConversionResult.scan_detection
# ---------------------------------------------------------------------------


class _FakePage:
    def __init__(self, text, image_count):
        self._text = text
        self._images = [(xref, 0) for xref in range(image_count)]

    def get_text(self):
        return self._text

    def get_images(self):
        return list(self._images)


class _FakeDoc:
    def __init__(self, pages, extract_image=None):
        self._pages = pages
        self.is_encrypted = False
        self.closed = False
        self._extract_image = extract_image or (lambda xref: {"image": b"\x89PNG", "ext": "png"})

    def __len__(self):
        return len(self._pages)

    def __getitem__(self, index):
        return self._pages[index]

    def extract_image(self, xref):
        return self._extract_image(xref)

    def close(self):
        self.closed = True


def _convert_with_fake_fitz(monkeypatch, tmp_path, pages, extract_image=None):
    import sys
    import types

    from backend.parsers import markitdown_converter as mc

    fake_fitz = types.ModuleType("fitz")
    doc = _FakeDoc(pages, extract_image)
    fake_fitz.open = lambda _path: doc
    monkeypatch.setitem(sys.modules, "fitz", fake_fitz)

    converter = mc.MarkitdownConverter()
    return converter._convert_pdf(tmp_path / "sample.pdf", tmp_path / "sample_images"), doc


def test_convert_pdf_reports_scanned_copy(monkeypatch, tmp_path):
    pages = [_FakePage("   \n", 1) for _ in range(8)]  # 每页一张图、无文本
    result, doc = _convert_with_fake_fitz(monkeypatch, tmp_path, pages)
    assert doc.closed is True
    assert result.page_count == 8
    assert result.scan_detection["is_scanned"] is True
    assert result.scan_detection["no_text_pages"] == 8


def test_convert_pdf_reports_not_scanned_for_text_pdf(monkeypatch, tmp_path):
    pages = [_FakePage("第一章 总则\n第一条 …", 0) for _ in range(8)]
    result, _doc = _convert_with_fake_fitz(monkeypatch, tmp_path, pages)
    assert result.scan_detection["is_scanned"] is False
    assert result.scan_detection["no_text_pages"] == 0
    assert "第一章 总则" in result.markdown_content  # 正文不受影响


def test_convert_pdf_image_count_counts_page_images_even_when_extraction_fails(monkeypatch, tmp_path):
    """超大图被跳过落盘，但页上确实有图——仍算"有页图"证据。"""

    def huge_image(_xref):
        return {"image": b"\x00" * (11 * 1024 * 1024), "ext": "png"}

    pages = [_FakePage("", 1) for _ in range(4)]
    result, _doc = _convert_with_fake_fitz(monkeypatch, tmp_path, pages, extract_image=huge_image)
    assert result.images == []  # 没有图被落盘
    assert result.scan_detection["is_scanned"] is True
    assert result.scan_detection["no_text_pages_with_image"] == 4


def test_convert_pdf_whitespace_only_text_counts_as_no_text_layer(monkeypatch, tmp_path):
    """复盘的扫描件特征是「没有文本层」：只有空白字符等同没有。"""
    pages = [_FakePage("  \t\n ", 1) for _ in range(5)]
    result, _doc = _convert_with_fake_fitz(monkeypatch, tmp_path, pages)
    assert result.scan_detection["is_scanned"] is True


def test_convert_pdf_other_formats_have_no_scan_detection(tmp_path):
    """docx/xlsx 路径不产生 scan_detection（None）——不会给非 PDF 写扫描件键。"""
    from backend.parsers.markitdown_converter import ConversionResult

    result = ConversionResult(markdown_content="x", images=[], page_count=None)
    assert result.scan_detection is None
