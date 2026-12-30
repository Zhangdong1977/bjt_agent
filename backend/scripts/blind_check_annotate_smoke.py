# -*- coding: utf-8 -*-
"""暗标检查批注文档的真实文档冒烟（任务 20；2026-12-24 起「每个问题逐处精确标注」）。

对一份真实 docx：先用方案化引擎跑出逐项结果与违规记录（内存 SQLite，不连任何库、不调模型 / OCR，做法同
``blind_check_engine_smoke.py``），再生成批注文档（每处问题一条批注 + 预览书签 + 锚点表），最后读回核对——
每条书签圈住的文字是不是文档模型给的违规区间、批注有没有落在文首汇总、每处问题是不是都有批注。
生成的文件放到 ``--out`` 目录，留给人工在 Word / WPS 里验证。

用法（在仓库根目录运行；文档路径当参数传，不要 cd 进样本目录）::

    python -I backend/scripts/blind_check_annotate_smoke.py <docx> [<docx> ...] --out <目录> [选项]

    --out <目录>          批注文档放哪（默认 ./out）
    --max-comments 3000   整份文档最多加多少条批注（0 = 不限）
    --max-per-item 0      每个检测项最多给多少处加批注（0 = 不限）
    --synthetic 0         另外构造多少条违规记录来测「上万条违规」的生成耗时（0 = 不测）
    --show 5              打印几条锚点的核对样例

**样本是不受信的下载文件**：只把它们当 docx 读（zip + XML），不执行其中任何内容；用 ``python -I`` 运行。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover
        pass


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="暗标检查批注文档 · 真实文档冒烟")
    parser.add_argument("documents", nargs="+", type=Path, help="待检 docx（可多份）")
    parser.add_argument("--out", type=Path, default=Path("out"))
    parser.add_argument("--max-comments", type=int, default=3000)
    parser.add_argument("--max-per-item", type=int, default=0)
    parser.add_argument("--synthetic", type=int, default=0, help="另外构造多少条违规记录测生成耗时")
    parser.add_argument("--show", type=int, default=5, help="打印几条锚点的核对样例")
    return parser.parse_args(argv)


def _squash(text: str) -> str:
    return "".join(text.split())


def run_engine(path: Path) -> tuple:
    """引擎跑一遍（内存库），返回 (逐项结果字典列表, 违规记录字典列表)。"""
    from backend.models import BlindCheckItemResult, BlindCheckTask, BlindCheckViolation
    from backend.models.blind_check_task import CHANNEL_WEB
    from backend.schemas.blind_check_scheme import SchemeSnapshot
    from backend.scripts.blind_check_engine_smoke import MemoryStore, build_items
    from backend.services import blind_check_annotate as ann
    from backend.services.blind_check_engine import SchemeCheckError, run_scheme_check

    items = build_items(argparse.Namespace(font="宋体", size="四号", heading_font="黑体", heading_size="三号", line_spacing="固定值25磅", margin="2.5厘米"))
    store = MemoryStore()
    try:
        task = BlindCheckTask(
            id="smoke-annotate", user_id="smoke", requirement_text="", channel=CHANNEL_WEB, status="running", document_id="smoke-document",
            scheme_snapshot=SchemeSnapshot(name="冒烟", source_kind="official", items=items).model_dump(mode="json"),
        )
        store.session.add(task)
        store.session.commit()
        store.session.refresh(task)
        store.document_path = str(path.resolve())
        try:
            result = asyncio.run(run_scheme_check(task, store, publish=lambda _type, _data: None))
        except SchemeCheckError as exc:
            raise SystemExit("引擎跑不起来：%s" % exc.message)
        item_rows = store.session.query(BlindCheckItemResult).order_by(BlindCheckItemResult.sort_order).all()
        record_rows = store.session.query(BlindCheckViolation).all()
        print("  引擎：违规 %d 处，落库 %d 行逐项结果 / %d 行违规记录" % (result["violation_count"], len(item_rows), len(record_rows)))
        return [ann._row_dict(row, ann._ITEM_FIELDS) for row in item_rows], [ann._row_dict(row, ann._RECORD_FIELDS) for row in record_rows]
    finally:
        store.dispose()


def synthetic_records(items: list, records: list, count: int, lengths: list) -> list:
    """在真实文档的段落上均匀铺 ``count`` 条违规记录（3 个检查项轮流），只用来测生成耗时。"""
    extra = []
    total = max(1, len(lengths))
    for n in range(count):
        paragraph = n % total + 1
        extra.append({
            "id": "syn-%d" % n, "item_result_id": items[0]["id"], "group_key": "body", "item_key": "font_names", "level": "fatal",
            "paragraph_index": paragraph, "char_start": 0, "char_end": min(3, lengths[paragraph - 1]), "story": "main",
            "section_index": 0, "location_label": "第 %d 段" % paragraph, "excerpt": "", "actual_display": "黑体 3 字",
            "detail": "要求宋体；本段有 3 个字不是：黑体 3 字",
        })
    return records + extra


def check_one(path: Path, args: argparse.Namespace, index: int) -> None:
    from backend.scripts.blind_check_engine_smoke import STATUS_NAMES
    from backend.services import blind_check_annotate as ann
    from backend.services import blind_check_anchors as anchors

    print("=" * 96)
    print("文档 %d：%s（%s 字节）" % (index, path.name, format(path.stat().st_size, ",")))
    source_bytes = path.read_bytes()
    items, records = run_engine(path)
    for item in items:
        if item["status"] in ("failed", "needs_confirmation"):
            print("  %s | 违规 %d | %s·%s" % (STATUS_NAMES.get(item["status"], item["status"]), item["violation_count"], item["group_label"], item["label"]))
    args.out.mkdir(parents=True, exist_ok=True)
    output = args.out / ann.download_name(path.name)
    manifest = args.out / (output.stem + ".anchors.json")
    stats = anchors.build_annotated_document(
        path, output, items, records, max_per_item=args.max_per_item, max_comments=args.max_comments, manifest_path=manifest
    )
    kinds = Counter(entry["kind"] for entry in stats.manifest["anchors"])
    print(
        "  生成：%s | 违规 %d → 定位 %d、未定位 %d | 批注 %d 条（上限未加 %d）| 书签 %d 对 | 精确到字 %d、整段 %d、节首/文首 %d、页眉页脚 %d"
        " | 未存明细 %d | 耗时 %d 毫秒 | %s 字节"
        % (output.name, len(records), stats.located, len(stats.unlocated), stats.comment_count, stats.skipped_by_limit, stats.bookmark_count,
           stats.precise, stats.whole_paragraph, stats.section_level, stats.header_footer, stats.unstored, stats.generation_ms,
           format(stats.output_bytes, ","))
    )
    print("  锚点种类：%s" % "、".join("%s %d" % (kind, kinds[kind]) for kind in anchors.ANCHOR_KINDS if kinds[kind]))
    assert path.read_bytes() == source_bytes, "原文件被改动了"
    verify(path, output, stats, args)
    if args.synthetic:
        from backend.services.blind_check_docx import load_docx

        lengths = [len(paragraph.text) for paragraph in load_docx(path).paragraphs]
        many = synthetic_records(items, records, args.synthetic, lengths)
        bulk = args.out / (output.stem + ".上万条.docx")
        started = time.perf_counter()
        bulk_stats = anchors.build_annotated_document(
            path, bulk, items, many, max_per_item=args.max_per_item, max_comments=args.max_comments,
            manifest_path=args.out / (bulk.stem + ".anchors.json"),
        )
        print(
            "  构造 %d 条违规记录（含原有 %d）：定位 %d、批注 %d 条、书签 %d 对 | 生成耗时 %d 毫秒（墙钟 %.2f 秒）| %s 字节 → %s"
            % (len(many), len(records), bulk_stats.located, bulk_stats.comment_count, bulk_stats.bookmark_count, bulk_stats.generation_ms,
               time.perf_counter() - started, format(bulk_stats.output_bytes, ","), bulk.name)
        )


def verify(source: Path, output: Path, stats: Any, args: argparse.Namespace) -> None:
    """读回核对：每对书签圈住的文字 = 文档模型给的违规区间；每处能定位的问题都有批注（没撞上限的）；
    没有文首汇总批注；批注范围正确嵌套。"""
    from backend.services import blind_check_annotate as ann
    from backend.services import blind_check_anchors as anchors
    from backend.services.blind_check_docx import load_docx
    from backend.services.blind_check_docx.model import MARKER_CHARS

    model = load_docx(source)
    marks = anchors.read_bookmarks(output)
    comments = anchors.read_annotations(output)
    # 1) 书签：每对圈住的文字就是模型给的区间
    mismatched = []
    samples = []
    for anchor in stats.anchors:
        if anchor.kind in (anchors.KIND_HEADER, anchors.KIND_FOOTER):
            continue
        paragraph = model.paragraph(anchor.anchor_paragraph)
        for placed, (start, end) in zip(anchor.placed, anchor.bookmarks):
            got = marks[start]["text"] if start in marks else None
            expected = "".join(ch for ch in paragraph.text[placed.start:placed.end] if ch not in MARKER_CHARS) if placed.has_text else ""
            if got is None or _squash(got) != _squash(expected) or marks[start]["paragraph_index"] != anchor.anchor_paragraph \
                    or marks.get(end, {}).get("text") != got:
                mismatched.append((anchor.violation_id, start))
            if len(samples) < args.show:
                samples.append((anchor, placed, got or "", paragraph))
    # 2) 批注：没有文首汇总；每处定位到的问题（没撞上限的）至少一条；范围正确嵌套
    assert not any(one["text"].startswith("【暗标检查批注】") for one in comments), "还有文首汇总批注"
    missing = [anchor.violation_id for anchor in stats.anchors if anchor.wants_comment and not anchor.comment_ids]
    assert not mismatched, "有 %d 对书签圈住的文字与违规区间不一致：%s" % (len(mismatched), mismatched[:5])
    assert not missing, "有 %d 处问题没有批注：%s" % (len(missing), missing[:5])
    _assert_nested(output)
    print("  核对：书签 %d 对全部与违规区间一致；批注 %d 条、没有文首汇总、范围正确嵌套；未定位 %d 处" % (
        stats.bookmark_count, stats.comment_count, len(stats.unlocated)))
    for anchor, placed, got, paragraph in samples:
        print("   · %s｜第 %s 段｜%s" % (anchor.kind, anchor.anchor_paragraph, anchor.record.get("detail") or "")[:60])
        print("       书签圈住的文字：%r" % got[:40])
        print("       该段原文（模型）：%r" % paragraph.visible_text[:40])


def _assert_nested(path: Path) -> None:
    import zipfile

    from lxml import etree

    tag = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if not name.startswith("word/") or not name.endswith(".xml"):
                continue
            stack: list = []
            for element in etree.fromstring(archive.read(name)).iter():
                if element.tag == tag + "commentRangeStart":
                    stack.append(element.get(tag + "id"))
                elif element.tag == tag + "commentRangeEnd":
                    assert stack and stack[-1] == element.get(tag + "id"), "批注范围交叉：%s（%s）" % (stack, name)
                    stack.pop()
            assert not stack, "%s 里有没闭合的批注范围" % name


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    for index, path in enumerate(args.documents, start=1):
        if not path.is_file() or path.suffix.lower() != ".docx":
            print("跳过（不是 .docx 文件）：%s" % path)
            continue
        check_one(path, args, index)
    return 0


if __name__ == "__main__":
    sys.exit(main())
