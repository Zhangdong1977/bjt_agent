# -*- coding: utf-8 -*-
"""暗标检查方案化引擎的真实文档冒烟（任务 07）。

直接调引擎入口 ``run_scheme_check``（不经 Celery、不连任何库、不调模型 / OCR）：对一份或多份真实招标文件
docx 跑首批 8 项，打印每项的状态、违规数、耗时、是否截断，以及每项的前几条违规记录。落库落在**内存 SQLite**
（环境里没有 aiosqlite：用同步会话包一层 async 壳，与单测同一做法），跑完即弃。

用法（在仓库根目录运行；文档路径当参数传，不要 cd 进样本目录）::

    python -I backend/scripts/blind_check_engine_smoke.py <docx> [<docx> ...] [选项]

    --font 宋体            正文字体（默认 宋体）
    --size 四号            正文字号（默认 四号）
    --heading-font 黑体    标题字体（默认 黑体）
    --heading-size 三号    标题字号（默认 三号）
    --line-spacing 固定值25磅   行距（默认 固定值25磅）
    --margin 2.5厘米       页边距，四个方向同一个要求（默认 2.5厘米）
    --show 3               每项打印前几条违规记录（默认 3，0 = 不打印）

要求原文按**服务端同一条规范化路径**（``services/blind_check_values.normalize_requirement`` + 仓库里的检测项目录）
换成机器值再交给引擎，与发起检查时一模一样；规范化不了的要求直接报错退出。

**样本是不受信的下载文件**：本脚本只把它们当 docx 读（zip + XML），不执行其中任何内容；用 ``python -I``
运行，不把样本目录放进 ``sys.path``，样本路径只当数据用。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:  # Windows 控制台不一定是 UTF-8：输出统一成 UTF-8，编不出的字符换成 ?
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover
        pass

MAX_FILE_BYTES = 200 * 1024 * 1024

#: 首批 8 项：(分组, 检测项, 选项名, 默认要求原文)。页边距四个方向各一条检查项，共用 --margin；
#: 开关项（纯黑、不允许页眉页脚）的要求原文按取值规范化的口径写「是」/「否」，数值项只写数值，
#: 含义在检测项名上——与页面上检查项列表「原文 + 检测项」的分工一致
FIRST_BATCH: tuple[tuple[str, str, str | None, str], ...] = (
    ("body", "font_names", "--font", "宋体"),
    ("body", "size_half_points", "--size", "四号"),
    ("body", "standard_black", None, "是"),
    ("heading", "font_names", "--heading-font", "黑体"),
    ("heading", "size_half_points", "--heading-size", "三号"),
    ("paragraph", "line_spacing", "--line-spacing", "固定值25磅"),
    ("pagesetup", "margin_top_cm", "--margin", "{margin}"),
    ("pagesetup", "margin_bottom_cm", "--margin", "{margin}"),
    ("pagesetup", "margin_left_cm", "--margin", "{margin}"),
    ("pagesetup", "margin_right_cm", "--margin", "{margin}"),
    ("pagesetup", "no_header_footer", None, "是"),
)

STATUS_NAMES = {
    "passed": "通过", "failed": "不通过", "needs_confirmation": "需人工确认", "not_supported": "暂不支持",
    "not_applicable": "不适用", "skipped": "未检查",
}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="暗标检查方案化引擎 · 真实文档冒烟（首批 8 项，内存库，不连任何服务）")
    parser.add_argument("documents", nargs="+", type=Path, help="待检 docx（可多份）")
    parser.add_argument("--font", default="宋体")
    parser.add_argument("--size", default="四号")
    parser.add_argument("--heading-font", default="黑体")
    parser.add_argument("--heading-size", default="三号")
    parser.add_argument("--line-spacing", default="固定值25磅")
    parser.add_argument("--margin", default="2.5厘米")
    parser.add_argument("--show", type=int, default=3, help="每项打印前几条违规记录（0 = 不打印）")
    return parser.parse_args(argv)


def build_items(args: argparse.Namespace) -> list:
    """要求原文 → 服务端规范化 → 方案快照里的检查项（与发起接口同一条路径）。"""
    from backend.schemas.blind_check_scheme import CheckItem, CheckItemSource
    from backend.services.blind_check_catalog import GROUP_LABELS, load_schema, schema_specs
    from backend.services.blind_check_values import normalize_requirement

    schema = load_schema()
    specs = schema_specs(schema)
    # (分组, 检测项) → (分组名, 检测项中文名)
    labels = {
        (group_key, field["key"]): (section.get("label") or GROUP_LABELS.get(group_key, group_key), field["label"])
        for group_key, section in schema["rule_schema"].items()
        for field in section["fields"]
    }
    options = {
        "--font": args.font, "--size": args.size, "--heading-font": args.heading_font,
        "--heading-size": args.heading_size, "--line-spacing": args.line_spacing, "--margin": args.margin,
    }
    items = []
    for group_key, item_key, option, template in FIRST_BATCH:
        raw = template.format(margin=args.margin) if "{margin}" in template else template
        if option is not None and option != "--margin":
            raw = options[option]
        spec = specs.get((group_key, item_key))
        if spec is None:
            raise SystemExit("检测项目录里没有 %s.%s（目录变了？）" % (group_key, item_key))
        normalized = normalize_requirement(spec, raw)
        if not normalized.ok or normalized.value is None:
            raise SystemExit("要求「%s」规范化失败（%s.%s）：%s" % (raw, group_key, item_key, normalized.error))
        group_label, label = labels.get((group_key, item_key), (GROUP_LABELS.get(group_key, group_key), item_key))
        items.append(
            CheckItem(
                group_key=group_key, item_key=item_key, group_label=group_label, label=label, raw=raw,
                value=normalized.value, display=normalized.display, warnings=list(normalized.warnings),
                level="fatal", level_source="scheme", enabled=True,
                source=CheckItemSource(kind="official", scheme_id="smoke", quote=raw),
            )
        )
    return items


# ---------------------------------------------------------------------------
# 内存库：任务 / 逐项结果 / 违规记录三张表按模型建在内存 SQLite 里；待检文档那一查询直接回答文件路径
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, value) -> None:
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class MemoryStore:
    """同步 SQLite 会话的 async 壳（引擎只用到 execute / add_all / commit / rollback）。"""

    def __init__(self) -> None:
        from sqlalchemy import create_engine
        from sqlalchemy.dialects import postgresql
        from sqlalchemy.orm import Session
        from sqlalchemy.schema import CreateTable

        from backend.models import BlindCheckItemResult, BlindCheckTask, BlindCheckViolation

        self.engine = create_engine("sqlite://")
        with self.engine.begin() as connection:
            for table in (BlindCheckTask.__table__, BlindCheckItemResult.__table__, BlindCheckViolation.__table__):
                ddl = str(CreateTable(table).compile(dialect=postgresql.dialect())).strip()
                connection.exec_driver_sql(
                    ddl.replace("JSONB", "TEXT")
                    .replace("TIMESTAMP WITH TIME ZONE", "TIMESTAMP")
                    .replace("TIMESTAMPTZ", "TIMESTAMP")
                )
        self.session = Session(self.engine)
        self.document_path: str | None = None

    async def execute(self, statement):
        if "from documents" in str(statement).lower():
            if self.document_path is None:
                return _Result(None)
            return _Result(type("_Document", (), {"file_path": self.document_path})())
        return self.session.execute(statement)

    def add_all(self, values) -> None:
        self.session.add_all(values)

    async def commit(self) -> None:
        self.session.commit()

    async def rollback(self) -> None:
        self.session.rollback()

    async def refresh(self, _value) -> None:
        pass

    def dispose(self) -> None:
        self.session.close()
        self.engine.dispose()


# ---------------------------------------------------------------------------
# 一份文档：跑引擎、打印
# ---------------------------------------------------------------------------


async def check_one(path: Path, items: list, *, show: int, index: int, total: int) -> dict:
    from backend.models import BlindCheckItemResult, BlindCheckTask, BlindCheckViolation
    from backend.models.blind_check_task import CHANNEL_WEB
    from backend.schemas.blind_check_scheme import SchemeSnapshot
    from backend.services.blind_check_engine import SchemeCheckError, run_scheme_check

    print("=" * 96)
    print("文档 %d/%d：%s（%s 字节）" % (index, total, path.name, format(path.stat().st_size, ",")))
    store = MemoryStore()
    try:
        task = BlindCheckTask(
            id="smoke-%d" % index, user_id="smoke", requirement_text="", channel=CHANNEL_WEB, status="running",
            document_id="smoke-document",
            scheme_snapshot=SchemeSnapshot(name="冒烟：首批 8 项", source_kind="official", items=items).model_dump(mode="json"),
        )
        store.session.add(task)
        store.session.commit()
        store.session.refresh(task)
        store.document_path = str(path.resolve())
        marks: list[tuple[str, float, dict]] = []  # (phase, perf_counter, 事件数据)：进度事件到达的时刻

        def publish(_event_type, data) -> None:
            marks.append((str(data.get("phase")), time.perf_counter(), dict(data)))

        started = time.perf_counter()
        try:
            result = await run_scheme_check(task, store, publish=publish)
        except SchemeCheckError as exc:
            print("  引擎跑不起来：%s" % exc.message)
            return {"path": path, "error": exc.message}
        print_report(store, result, marks, started, show)
        return {"path": path, "result": result}
    finally:
        store.dispose()


def _mark(marks: list[tuple[str, float, dict]], phase: str, fallback: float) -> float:
    return next((mark for name, mark, _data in marks if name == phase), fallback)


def print_report(store: MemoryStore, result: dict, marks: list[tuple[str, float, dict]], started: float, show: int) -> None:
    from backend.models import BlindCheckItemResult, BlindCheckViolation
    from sqlalchemy import case

    loaded = _mark(marks, "document_loaded", started)
    classified = _mark(marks, "classified", loaded)
    loaded_data = next((data for name, _mark, data in marks if name == "document_loaded"), {})
    classified_data = next((data for name, _mark, data in marks if name == "classified"), {})
    phases = list(dict.fromkeys(name for name, _mark, _data in marks))  # 去重、保持先后
    counts = {phase: sum(1 for name, _mark, _data in marks if name == phase) for phase in phases}
    print(
        "  文档：%s 段 / %s 节；可判范围：正文 %s 段、标题 %s 段"
        % (loaded_data.get("paragraph_count", "?"), loaded_data.get("section_count", "?"),
           classified_data.get("body_paragraphs", "?"), classified_data.get("heading_paragraphs", "?"))
    )
    print("  进度：" + " → ".join("%s×%d" % (phase, counts[phase]) if counts[phase] > 1 else phase for phase in phases))
    print("  状态 | 违规数 | 截断 | 本项耗时(秒) | 分组·检测项 | 要求 → 实际概况")
    rows = store.session.query(BlindCheckItemResult).order_by(BlindCheckItemResult.sort_order).all()
    item_marks = [mark for name, mark, _data in marks if name == "item_checked"]
    previous = classified
    for row, mark in zip(rows, item_marks):
        elapsed, previous = mark - previous, mark
        summary = (row.actual_summary or "—")[:70]
        print(
            "  %s | %d | %s | %.3f | %s·%s | %s → %s"
            % (STATUS_NAMES.get(row.status, row.status), row.violation_count, "是" if row.truncated else "否", elapsed,
               row.group_label, row.label, (row.expected_display or "—")[:32], summary)
        )
        if row.status not in ("passed", "failed") and row.coverage_note:
            print("        说明：%s" % row.coverage_note[:160])
        if show and row.violation_count:
            order = (case((BlindCheckViolation.paragraph_index.is_(None), 1), else_=0), BlindCheckViolation.paragraph_index)
            sample = (
                store.session.query(BlindCheckViolation).filter(BlindCheckViolation.item_result_id == row.id)
                .order_by(*order).limit(show).all()
            )
            for violation in sample:
                print("        · %s｜%s" % (violation.location_label or violation.story, (violation.detail or "")[:120]))
                if violation.excerpt:
                    print("          摘录：%s" % violation.excerpt[:90])
    stored = store.session.query(BlindCheckViolation).count()
    print(
        "  合计：违规 %d 处 | 耗时 %.2f 秒（读文档 %.2f / 归类 %.2f）| 落库 %d 行逐项结果 / %d 行违规记录（内存库，已弃）"
        % (result["violation_count"], result["elapsed_seconds"], loaded - started, classified - loaded, len(rows), stored)
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    paths: list[Path] = []
    for path in args.documents:
        if not path.is_file():
            print("跳过（不是文件）：%s" % path)
        elif path.suffix.lower() != ".docx":
            print("跳过（不是 .docx）：%s" % path)
        elif path.stat().st_size > MAX_FILE_BYTES:
            print("跳过（超过 %d MB）：%s" % (MAX_FILE_BYTES // (1024 * 1024), path))
        else:
            paths.append(path)
    if not paths:
        print("没有可检查的 docx")
        return 2
    items = build_items(args)
    print("方案：首批 8 项，要求原文经服务端规范化成机器值")
    for item in items:
        print("  %s·%s = %s  ←「%s」" % (item.group_label, item.label, item.display, item.raw))
    for index, path in enumerate(paths, start=1):
        asyncio.run(check_one(path, items, show=args.show, index=index, total=len(paths)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
