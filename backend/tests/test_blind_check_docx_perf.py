"""性能探针：约 13,000 段（含表格内段落）的合成文档，load_docx 要在宽松的上限内完成。

样本对应真实 466 页 / 约 13,000 段的投标文件（任务书的验收项）：6 种段落样式、表格样式与条件格式、
三级编号、混合直接格式（见 blind_check_docx_fixtures.synthetic_document）。用 ``-s`` 运行能看到实测耗时
与文档规模；耗时只在控制台输出，不写进断言之外的任何地方。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from backend.services.blind_check_docx import DocxDocument, build_segments, load_docx
from backend.tests import blind_check_docx_fixtures as fx

pytestmark = pytest.mark.unit

TARGET_PARAGRAPHS = 13_000
#: 宽松上限：只防实现回退到平方级；任务书的参考线是 10 秒，实测值见本文件的输出
BOUND_SECONDS = 60.0


@pytest.fixture(scope="module")
def big_document(tmp_path_factory) -> Path:
    builder = fx.synthetic_document(TARGET_PARAGRAPHS)
    return builder.save(tmp_path_factory.mktemp("perf") / "big.docx")


def load_timed(path: Path) -> tuple[float, DocxDocument]:
    start = time.perf_counter()
    document = load_docx(path)
    return time.perf_counter() - start, document


def test_load_time_of_13k_paragraph_document(big_document, tmp_path):
    timings = []
    for _ in range(3):
        elapsed, document = load_timed(big_document)
        timings.append(elapsed)
        assert elapsed < BOUND_SECONDS, "13,000 段的文档装载耗时 %.2fs，超过上限 %.0fs" % (elapsed, BOUND_SECONDS)
    best, median = min(timings), sorted(timings)[1]

    # 规模与结构
    assert len(document.paragraphs) == TARGET_PARAGRAPHS
    assert len(document.sections) == 1
    assert len(document.tables) == 94
    assert document.warnings == []
    assert [p.index for p in document.paragraphs] == list(range(1, TARGET_PARAGRAPHS + 1))
    run_count = sum(len(p.runs) for p in document.paragraphs)
    assert 30_000 < run_count < 50_000

    # 格式确实解析了（不是空壳）
    heading = document.paragraph(1)
    assert (heading.style_id, heading.props.outline_level, heading.runs[0].props.bold, heading.runs[0].props.size) == (
        "Heading1", 0, True, 32)
    cell_paragraph = document.tables[0].cell_at(0, 0).paragraphs[0]
    assert cell_paragraph.table_index == 1
    assert cell_paragraph.runs[0].props.bold is True  # 表格样式 firstRow 的加粗
    assert cell_paragraph.runs[0].props.size == 21
    assert cell_paragraph.cell.shading.fill == "D9E2F3"
    numbered = next(p for p in document.paragraphs if p.props.style_id == "NumberItem")
    assert (numbered.props.num_id, numbered.props.ilvl) == (1, 1)
    assert numbered.props.numbering_level.lvl_text == "%1.%2"

    # 片段切分也要在合理时间内
    start = time.perf_counter()
    segment_count = sum(len(build_segments(p)) for p in document.paragraphs)
    segment_seconds = time.perf_counter() - start
    assert segment_seconds < BOUND_SECONDS
    assert segment_count >= run_count / 5  # 平均每段 1～5 个 run，片段数不应少得离谱

    print(
        "\n[perf] 合成文档 %.2f MB（压缩后）：%d 段 / %d 节 / %d 表 / %d 个 run / %d 个片段\n"
        "[perf] load_docx 三次耗时：%s；最优 %.2fs，中位 %.2fs（上限 %.0fs；任务参考线 10s）\n"
        "[perf] build_segments 全文 %.3fs；装载 %.3f ms/段（%.3f s/千段）" % (
            os.path.getsize(big_document) / 1024 / 1024,
            len(document.paragraphs), len(document.sections), len(document.tables), run_count, segment_count,
            " / ".join("%.2fs" % t for t in timings), best, median, BOUND_SECONDS,
            segment_seconds, best / len(document.paragraphs) * 1000, best / len(document.paragraphs) * 1000,
        )
    )


def test_load_time_scales_about_linearly(tmp_path):
    """1,300 段与 13,000 段的耗时应大致成比例（留了 60 倍 + 2 秒的余量，只防平方级回退）。"""
    small = fx.synthetic_document(TARGET_PARAGRAPHS // 10).save(tmp_path / "small.docx")
    small_timings = [load_timed(small)[0] for _ in range(3)]
    big = fx.synthetic_document(TARGET_PARAGRAPHS).save(tmp_path / "big.docx")
    big_timings = [load_timed(big)[0] for _ in range(3)]
    small_best, big_best = min(small_timings), min(big_timings)
    assert big_best < 60 * small_best + 2.0, (small_best, big_best)
    print(
        "\n[perf] 线性度：1,300 段最优 %.3fs，13,000 段最优 %.2fs（%.3f s/千段 vs %.3f s/千段）" % (
            small_best, big_best, small_best / 1.3, big_best / 13.0,
        )
    )
