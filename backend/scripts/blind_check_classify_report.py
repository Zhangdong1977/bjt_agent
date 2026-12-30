"""docx 段落归类报告（doc/workspace/49-blind-check-web-scheme.md 任务 04）：拿真实文档人工核对归类效果。

输入一个或多个 docx：装载文档模型 → 段落归类 → 打印归类统计、归不出类与低置信段落的清单。
只读文档，不连数据库、不连 Redis、不调模型。

用法（仓库根目录）::

    python -m backend.scripts.blind_check_classify_report 某文档.docx
    python -m backend.scripts.blind_check_classify_report a.docx b.docx --json 报告.json   # 结构化结果另存
    python -m backend.scripts.blind_check_classify_report 某文档.docx --all               # 逐段打印归类（默认只打清单）
    python -m backend.scripts.blind_check_classify_report 某文档.docx --story textbox     # 另列某个非正文故事的段落
    加 --limit 300 限制每份清单最多打印多少行（默认 100；--all 逐段打印不受限）

有疑似标题（没套标题样式、低置信的标题）时，在「低置信」清单之后单列出其中只凭居中短行认出的那些。

读不了 docx（不是 docx、XML 损坏、Strict 格式）时打印原因、退出码 1；一个文件读不了不影响其它文件。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Optional

if __package__ in (None, ""):  # 按路径直接运行时也能找到 backend 包
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

LABELS = {
    "heading": "标题", "body": "正文", "table_text": "表格内文字", "textbox": "文本框", "caption": "题注", "toc": "目录",
    "cover": "封面", "empty": "空段落", "figure": "只有图形", "header": "页眉", "footer": "页脚", "note": "脚注尾注",
    "comment": "批注", "unknown": "归不出类",
}
CONFIDENCE = {"high": "高", "medium": "中", "low": "低"}
UNAVAILABLE_LABELS = {
    "heading": "标题", "body": "正文", "table_text": "表格内文字", "textbox": "文本框", "caption": "题注", "toc": "目录",
    "cover": "封面",
}


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="docx 段落归类报告")
    parser.add_argument("paths", nargs="+", help="docx 文件路径（可给多个）")
    parser.add_argument("--all", action="store_true", help="逐段打印归类结果（段序号｜类别｜级别｜置信｜摘录｜依据）")
    parser.add_argument("--story", help="另列某个非正文故事的段落：textbox / header / footer / footnote / endnote / comment")
    parser.add_argument("--limit", type=int, default=100, help="每份清单最多打印多少行（默认 100）")
    parser.add_argument("--json", help="把结构化结果（每个文件一份 classification_report）另存为 JSON")
    return parser.parse_args(argv)


def classify_path(path: Path) -> tuple[Any, Any, dict[str, float]]:
    from backend.services.blind_check_docx import load_docx
    from backend.services.blind_check_docx.classify import classify_document

    started = time.perf_counter()
    document = load_docx(path)
    loaded = time.perf_counter()
    results = classify_document(document)
    return document, results, {"load": loaded - started, "classify": time.perf_counter() - loaded}


def as_entry(item: Any) -> dict[str, Any]:
    """清单的一行（字典）：归类结果的段落对象或报告里的条目都转成同一形状。"""
    if isinstance(item, dict):
        return item
    return {"location": item.location, "category": item.category, "level": item.level,
            "confidence": item.confidence, "excerpt": item.excerpt, "reason": item.reason}


def line(entry: dict[str, Any]) -> str:
    """定位｜类别｜级别｜置信｜「摘录」｜依据。"""
    return "%s｜%s｜%s｜%s｜「%s」｜%s" % (
        entry["location"], LABELS[entry["category"]], "%d 级" % entry["level"] if entry["level"] else "-",
        CONFIDENCE[entry["confidence"]], entry["excerpt"], entry["reason"])


def print_listing(title: str, items: list[Any], limit: int) -> None:
    entries = [as_entry(item) for item in items]
    print("----- %s（%d 段）-----" % (title, len(entries)))
    for entry in entries[:limit]:
        print("  " + line(entry))
    if len(entries) > limit:
        print("  …还有 %d 段未列出（--limit 调大）" % (len(entries) - limit))


def print_report(path: Path, document: Any, results: Any, seconds: dict[str, float], args: argparse.Namespace) -> None:
    from backend.services.blind_check_docx.classify import classification_report, heading_checks_available

    report = classification_report(results)
    counts = report["categories"]
    paragraphs = report["paragraphs"]
    print("\n" + "=" * 100)
    print("# %s" % path)
    print("正文 %d 段（文本框 %d、页眉 %d、页脚 %d、脚注 %d、尾注 %d、批注 %d）；%d 节、%d 表；装载 %.3fs，归类 %.3fs；warnings：%s" % (
        paragraphs["main"], paragraphs["textbox"], paragraphs["header"], paragraphs["footer"], paragraphs["footnote"],
        paragraphs["endnote"], paragraphs["comment"], len(document.sections), len(document.tables),
        seconds["load"], seconds["classify"], "无" if not document.warnings else ""))
    for warning in document.warnings:
        print("  [warning] " + warning)
    print("各类段数：" + "｜".join("%s %d" % (LABELS[name], counts[name]) for name in LABELS))
    confidence = report["confidence"]
    print("置信：高 %d｜中 %d｜低 %d" % (confidence["high"], confidence["medium"], confidence["low"]))
    levels = report["heading_levels"]
    print("各级标题（高 / 中置信）：" + "｜".join("%s 级 %d" % (level, levels[level]) for level in levels))
    low = report["heading_levels_low_confidence"]
    if any(low.values()):
        print("低置信标题（按推断的级别）：" + "｜".join("%s %d" % ("级别看不出" if k == "unknown" else k + " 级", v) for k, v in low.items() if v))
    for name, label in (("cover", "封面区"), ("toc", "目录")):
        span = report[name]
        if span:
            print("%s：第 %d–%d 段（%d 段，%s置信）" % (label, span["start"], span["end"], span["paragraphs"], CONFIDENCE[span["confidence"]]))
    if report["table_roles"]:
        print("表格内带信号的段落（按表格内文字计）：" + "｜".join(
            "%s %d" % (LABELS[name], count) for name, count in report["table_roles"].items()))
    note = heading_checks_available(document, results)
    print("标题类检查项：" + ("可用" if note is None else "需降级——" + note))
    for category, text in report["unavailable"].items():
        if category != "heading":
            print("  [降级·%s] %s" % (UNAVAILABLE_LABELS.get(category, category), text))
    if report["notes"]:
        print("说明：")
        for item in report["notes"]:
            print("  - " + item)
    print_listing("归不出类", report["unknown"], args.limit)
    print_listing("低置信", report["low_confidence"], args.limit)
    suspects = list(results.suspect_headings)  # 任务 39：没套标题样式的疑似标题（低置信标题），单列出来便于人工核对
    layout = [c for c in suspects if c.by_layout]
    if layout:
        print_listing(
            "疑似标题（共 %d 段，没套标题样式、低置信，既不按正文也不按可靠标题检查，请人工核对；"
            "下面是其中只凭居中短行认出的 %d 段，带手工编号的见上面「低置信」清单）" % (len(suspects), len(layout)),
            layout, args.limit)
    if args.story:
        print_listing("故事 %s" % args.story, list(results.of_story(args.story)), args.limit)
    if args.all:
        print_listing("正文逐段", list(results.main), 10 ** 9)


def main(argv: Optional[list[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):  # Windows 控制台不是 UTF-8 时别因为一个字符打印失败
        sys.stdout.reconfigure(errors="replace")
    args = parse_args(argv)
    from backend.services.blind_check_docx import DocxLoadError

    saved: list[dict[str, Any]] = []
    failed = 0
    for raw in args.paths:
        path = Path(raw)
        try:
            document, results, seconds = classify_path(path)
        except DocxLoadError as exc:
            failed += 1
            print("\n" + "=" * 100 + "\n# %s\n[error] %s" % (path, exc))
            continue
        print_report(path, document, results, seconds, args)
        if args.json:
            from backend.services.blind_check_docx.classify import classification_report

            saved.append({"path": str(path), "seconds": seconds, "report": classification_report(results)})
    if args.json and saved:
        Path(args.json).write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\n[json] 已存到 %s" % args.json)
    return 1 if failed and failed == len(args.paths) else 0


if __name__ == "__main__":
    sys.exit(main())
