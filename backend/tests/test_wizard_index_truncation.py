# -*- coding: utf-8 -*-
"""素材索引静默截断（33 号 §1.3）——纯逻辑性质测试，不连库/Redis。

背景（32 号 §5.2）：146,366 字的概算书只索引到第 43,926 行、其后 66% 未进索引，
索引任务却显示 completed / 已索引。根因是 200 块上限到顶后直接丢弃、无日志无状态。

上限语义改为「字数预算 + 块数上限」取先到者；截断必须带出 truncated 标志与覆盖率。
"""
from __future__ import annotations

import random

import pytest

from backend.agent import bid_wizard_agent as wiz

# ------------------------------------------------------------------ 覆盖率/文案纯函数


def test_covered_char_ratio_bounds_and_full():
    assert wiz.covered_char_ratio(0, 0) == 1.0
    assert wiz.covered_char_ratio(100, 100) == 1.0
    assert wiz.covered_char_ratio(120, 100) == 1.0  # 防御：covered 不可能 > total，按满算
    assert wiz.covered_char_ratio(34, 100) == 0.34


def test_coverage_header_full_and_partial_wording():
    assert wiz.material_coverage_header(1234, 1234) == "<!-- 索引范围：本文档共 1234 字，已全部索引 -->"
    # 1200/1234 = 97.2%：不是全部，就如实说前 97%
    assert wiz.material_coverage_header(1234, 1200) == "<!-- 索引范围：本文档共 1234 字，已索引前 97%（其后的内容未参与生成） -->"
    partial = wiz.material_coverage_header(100_000, 34_000)
    assert partial == "<!-- 索引范围：本文档共 100000 字，已索引前 34%（其后的内容未参与生成） -->"
    # 四舍五入到 100% 但未全覆盖时不能说「已全部索引」——99.6% 仍要说清有余量未索引
    assert "已索引前 99%" in wiz.material_coverage_header(1000, 996)


def test_truncated_error_prefix_and_wording():
    # 零迁移：status 仍为 indexed，说明写进 index_error，以固定前缀开头供前端识别
    message = wiz.material_truncated_error(34_000, 100_000, "chars")
    assert message.startswith(wiz.MATERIAL_TRUNCATED_PREFIX + " 34%")
    assert "其余内容未参与生成" in message
    assert "字数上限" in message
    assert "块数上限" in wiz.material_truncated_error(1, 2, "chunks")
    assert len(message) <= 100  # 远低于 index_error 的既有写入口径 str(exc)[:2_000]


# ------------------------------------------------------------------ 行为：生产同型文档


def _short_paragraph_doc(total_chars: int, *, paragraph_chars: int = 110) -> str:
    """短段落密集文档：每段约 111 字且各自独立成块（用标题分隔——切块器按标题分块，
    连续无标题的段落会打包进同一块，那就测不到「块数上限」了）。"""
    unit_template = "## 分项 %d\n\n%s。\n\n"
    body_unit = "段落" * 50  # 100 字 + 标题行 ≈ 111 字/块（生产最小块）
    parts: list[str] = []
    size = 0
    index = 0
    while size < total_chars:
        piece = unit_template % (index, body_unit)
        parts.append(piece)
        size += len(piece)
        index += 1
    return "# 概算书\n\n" + "".join(parts)


def _long_table_doc(total_chars: int) -> str:
    """长表格文档：无标题分隔的表格行打包成 ~1,500 字/块（生产最大块 732 字的同型）。"""
    row = "| 序号 | 工程名称 | 单位 | 工程量 | 单价 | 合价 |\n"
    repeats = total_chars // len(row) + 1
    return "# 工程量清单\n\n" + row * repeats


def test_150k_short_paragraph_doc_is_not_truncated():
    # 旧上限 200 块 × 111 字 ≈ 2.3 万字即截断（只覆盖 15%）；字数预算 300k 下 150k 全量进索引
    doc = _short_paragraph_doc(150_000)
    result = wiz.split_material_chunks_with_stats(doc)
    assert result.truncated is False
    assert result.covered_chars == result.total_chars
    # 块数确实远超旧上限 200（≈1,300 块，证明瓶颈已不是块数）
    assert len(result.chunks) > 1_000
    assert len(result.chunks) < wiz.MATERIAL_MAX_CHUNKS


def test_900_cap_would_still_truncate_150k_short_doc():
    """取值依据的反例：方案里举例的 900 块对 150k 字短段落文档仍会先到（截在约 10 万字），
    不满足「150k 字短段落文档不截断」的验收——所以块数上限取 3_000 而不是 900。"""
    doc = _short_paragraph_doc(150_000)
    result = wiz.split_material_chunks_with_stats(doc, max_chunks=900)
    assert result.truncated is True and result.limit_reason == "chunks"
    assert len(result.chunks) == 900


def test_150k_long_table_doc_behaviour():
    """150k 字长表格：字数预算内，不应截断（与短段落文档同一结论——覆盖率不再相差 6 倍）。"""
    doc = _long_table_doc(150_000)
    result = wiz.split_material_chunks_with_stats(doc)
    assert result.truncated is False
    assert result.covered_chars == result.total_chars


def test_doc_over_char_budget_is_truncated_with_correct_ratio():
    # 生产概算书 146k 字在 300k 预算内；构造 460k 字验证超预算截断
    doc = _long_table_doc(460_000)
    result = wiz.split_material_chunks_with_stats(doc)
    assert result.truncated is True
    assert result.limit_reason == "chars"
    # 进索引的分块字符数不超预算；覆盖位置是原文偏移（≥ 分块字符数，标题/空行算已索引到）
    assert sum(len(c["text"]) for c in result.chunks) <= wiz.MATERIAL_MAX_CHARS
    assert result.covered_chars <= result.total_chars
    # 覆盖率 = 已索引位置 / 全文，数值可对账
    assert result.covered_ratio == pytest.approx(result.covered_chars / result.total_chars, abs=1e-9)
    assert 0.6 < result.covered_ratio < 0.7  # 300k / 460k ≈ 65%


def test_exact_budget_boundary_is_not_truncated():
    """恰好等于预算：全部进索引、不算截断（边界不能多报一次截断）。"""
    title = "# T\n"  # 4 个字符
    body = "字" * (wiz.MATERIAL_MAX_CHARS - len(title))
    doc = title + body
    assert len(doc) == wiz.MATERIAL_MAX_CHARS
    result = wiz.split_material_chunks_with_stats(doc)
    assert result.covered_chars == result.total_chars == wiz.MATERIAL_MAX_CHARS
    assert sum(len(c["text"]) for c in result.chunks) == wiz.MATERIAL_MAX_CHARS - len(title)
    assert result.truncated is False


def test_one_char_over_budget_is_truncated():
    """正文比字数预算多 1 个字 → 那 1 个字进不了索引：truncated=True，且只丢 1 个字。"""
    budget = wiz.MATERIAL_MAX_CHARS
    body = "字" * (budget + 1)
    result = wiz.split_material_chunks_with_stats(body)
    assert len(body) == budget + 1
    assert result.truncated is True
    assert result.limit_reason == "chars"
    assert sum(len(c["text"]) for c in result.chunks) == budget
    assert result.covered_chars == result.total_chars - 1


def test_title_and_blank_lines_do_not_consume_budget():
    """标题行/空行不占字数预算（预算只算进索引的分块文本）：正文恰好 = 预算 时全量进索引。"""
    budget = wiz.MATERIAL_MAX_CHARS
    body = "字" * budget
    result = wiz.split_material_chunks_with_stats("# T\n\n" + body + "\n\n")
    assert sum(len(c["text"]) for c in result.chunks) == budget
    assert result.truncated is False
    assert result.covered_chars == result.total_chars


def test_chunk_cap_still_protects_tiny_chunks():
    """块数上限仍生效（防超多小块）：max_chunks 先到 → limit_reason=chunks。
    每段用标题分隔，保证一段一块。"""
    doc = "".join("## 小节 %d\n\n内容%d。\n\n" % (i, i) for i in range(500))
    result = wiz.split_material_chunks_with_stats(doc, max_chunks=10)
    assert result.truncated is True
    assert result.limit_reason == "chunks"
    assert len(result.chunks) == 10


def test_chunk_cap_headroom_vs_production_min_chunk():
    """取值依据：生产每块 111～732 字。块数上限须 ≥ 字数预算 / 最小块尺寸，
    才能保证预算内任何块尺寸分布都先到字数上限（而不是被块数先截断）。"""
    min_chunk = 111  # 生产实测最小块
    assert wiz.MATERIAL_MAX_CHUNKS >= wiz.MATERIAL_MAX_CHARS // min_chunk  # 300_000/111 ≈ 2703
    assert wiz.MATERIAL_MAX_CHUNKS == 3_000


def test_legacy_split_returns_list_and_matches_stats_chunks():
    """split_material_chunks 向后兼容：仍返回 list（既有调用方/测试不变）。"""
    doc = _short_paragraph_doc(5_000)
    legacy = wiz.split_material_chunks(doc)
    stats = wiz.split_material_chunks_with_stats(doc)
    assert isinstance(legacy, list)
    assert legacy == stats.chunks
    assert [c["no"] for c in legacy] == list(range(1, len(legacy) + 1))


def test_empty_and_plain_input():
    assert wiz.split_material_chunks("") == []
    result = wiz.split_material_chunks_with_stats("")
    assert (result.truncated, result.covered_chars, result.total_chars) == (False, 0, 0)
    single = wiz.split_material_chunks_with_stats("第一段。\n\n第二段。")
    assert len(single.chunks) == 1 and single.truncated is False


def test_oversized_paragraph_hard_split_conserves_chars():
    """单段超长硬切：各片拼起来必须等于原段（不丢字、不重复）。"""
    paragraph = "这是一句用于测试硬切是否守恒的话。" * 400
    result = wiz.split_material_chunks_with_stats(paragraph, max_chars=300)
    assert result.truncated is False
    assert "".join(c["text"] for c in result.chunks) == paragraph
    assert all(len(c["text"]) <= 300 for c in result.chunks)


# ------------------------------------------------------------------ index.md 头部


def test_write_material_index_prepends_coverage_header(tmp_path):
    doc = _long_table_doc(460_000)
    result = wiz.split_material_chunks_with_stats(doc)
    wiz.write_material_index(
        tmp_path,
        "w1",
        "d1",
        result.chunks,
        {},
        coverage=(result.total_chars, result.covered_chars),
    )
    text = (tmp_path / "bid-wizard" / "w1" / "materials" / "d1" / "index.md").read_text(encoding="utf-8")
    assert text.startswith("<!-- 索引范围：本文档共 ")
    assert "已索引前 " in text and "%（其后的内容未参与生成） -->" in text
    # 表格在其后
    assert "| 编号 | 标题 | 摘要 | 关键词 |" in text


def test_write_material_index_full_doc_header_and_toc_order(tmp_path):
    doc = "# 公司简介\n\n专注智慧城市。"
    result = wiz.split_material_chunks_with_stats(doc)
    wiz.write_material_index(
        tmp_path, "w1", "d1", result.chunks, {}, toc_text="- 总体方案", coverage=(result.total_chars, result.covered_chars)
    )
    text = (tmp_path / "bid-wizard" / "w1" / "materials" / "d1" / "index.md").read_text(encoding="utf-8")
    # 头部行在最前，历史目录小节其次，表格最后
    assert text.startswith("<!-- 索引范围：本文档共 ")
    assert "已全部索引 -->" in text
    assert text.index(wiz.TOC_REFERENCE_HEADING) < text.index("| 编号 | 标题 | 摘要 | 关键词 |")


def test_write_material_index_without_coverage_keeps_legacy_layout(tmp_path):
    """不传 coverage（旧调用方）→ 不写头部行，布局与改前逐字节一致。"""
    chunks = wiz.split_material_chunks("# 公司简介\n\n专注智慧城市。")
    wiz.write_material_index(tmp_path, "w1", "d1", chunks, {}, toc_text="- 总体方案")
    text = (tmp_path / "bid-wizard" / "w1" / "materials" / "d1" / "index.md").read_text(encoding="utf-8")
    assert not text.startswith("<!-- 索引范围")
    assert text.startswith(wiz.TOC_REFERENCE_HEADING)


# ------------------------------------------------------------------ 随机形状性质测试

_SENTINEL = "。"


def _random_doc(rng: random.Random) -> tuple[str, dict[str, int]]:
    kind = rng.choice(("short", "mixed", "table", "long"))
    target = rng.randint(0, 700_000)
    parts: list[str] = []
    size = 0
    heading_no = 0
    while size < target:
        roll = rng.random()
        if roll < 0.08:
            heading_no += 1
            piece = "\n## 小节 %d\n" % heading_no
        elif kind == "table" or (kind == "mixed" and roll < 0.5):
            piece = "| %d | 项目 | 单位 | %d | %d |\n" % (heading_no, rng.randint(1, 999), rng.randint(1, 99))
        elif kind == "long" or (kind == "mixed" and roll < 0.7):
            piece = ("内容" * rng.randint(300, 1_200)) + _SENTINEL + "\n\n"
        else:
            piece = ("短句" * rng.randint(1, 60)) + _SENTINEL + "\n\n"
        parts.append(piece)
        size += len(piece)
    return "".join(parts), {"kind": kind, "target": target}


@pytest.mark.parametrize("seed", range(200))
def test_property_random_shapes(seed):
    rng = random.Random(seed)
    doc, meta = _random_doc(rng)
    budget = rng.choice((300, 1_000, 5_000, 30_000, wiz.MATERIAL_MAX_CHARS))
    cap = rng.choice((3, 7, 50, wiz.MATERIAL_MAX_CHUNKS))
    max_chars = rng.choice((50, 120, 1_500))
    result = wiz.split_material_chunks_with_stats(
        doc, max_chars=max_chars, max_total_chars=budget, max_chunks=cap
    )

    emitted = sum(len(c["text"]) for c in result.chunks)  # 实际进索引的分块字符数
    # ① 覆盖口径＝原文字符位置（与 len(markdown) 同口径）：恒有 covered ≤ total；
    #    分块文本量 ≤ covered（标题行/空行不进分块，但算「已索引到」）；预算按 emitted 计
    assert result.covered_chars <= result.total_chars, meta
    assert result.total_chars == len(doc), meta
    assert emitted <= result.covered_chars or emitted == 0, meta
    assert emitted <= budget, meta
    assert len(result.chunks) <= cap, meta

    # ② 不截断 ⇔ 全部覆盖；此时块数/字数都没触顶
    if not result.truncated:
        assert result.covered_chars == result.total_chars, meta
        assert result.covered_ratio == 1.0, meta
        assert result.limit_reason == ""
        assert len(result.chunks) < cap or emitted < budget, meta
    else:
        # ③ 截断：预算或块数至少一个触顶（先到者），头部行百分比与 covered/total 一致（误差 ≤1%）
        assert emitted >= budget - max_chars or len(result.chunks) == cap, meta
        assert result.covered_chars < result.total_chars, meta
        assert result.limit_reason in ("chars", "chunks"), meta
        header = wiz.material_coverage_header(result.total_chars, result.covered_chars)
        percent = int(header.split("已索引前 ")[1].split("%")[0])
        truth = 100.0 * result.covered_chars / result.total_chars
        assert abs(percent - truth) <= 1.0, meta
        error = wiz.material_truncated_error(result.covered_chars, result.total_chars, result.limit_reason)
        assert error.startswith(wiz.MATERIAL_TRUNCATED_PREFIX + " %d" % percent), meta

    # ④ 每块不超过 max_chars、编号连续、文本非空
    assert all(0 < len(c["text"]) <= max_chars for c in result.chunks), meta
    assert [c["no"] for c in result.chunks] == list(range(1, len(result.chunks) + 1)), meta

    # ⑤ 不截断 ⇒ 无静默丢失（改前 bug 的本质：满上限直接丢弃、无日志无状态）——
    #    原文每一个非标题、非空、且本身不超过 max_chars 的「行」都必须在某个分块文本里原样出现
    #    （超过 max_chars 的长行会被硬切到相邻分块，属于既有行为，不在此断言范围）
    if not result.truncated:
        joined = "\n".join(c["text"] for c in result.chunks)
        for raw_line in doc.splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#") and len(line) <= max_chars:
                assert line in joined, (meta, line[:40])


def test_property_percentage_matches_covered_over_total_when_truncated():
    """头部行「已索引前 M%」与 covered/total 一致（误差 ≤1%）——固定样例逐一核对。"""
    for total, covered in ((100_000, 34_000), (100_000, 1), (7, 3), (1_000_000, 999_999), (3, 1)):
        header = wiz.material_coverage_header(total, covered)
        percent = int(header.split("已索引前 ")[1].split("%")[0])
        assert abs(percent - 100.0 * covered / total) <= 1.0
