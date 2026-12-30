"""官方方案库装载核对（任务 09）：经服务装载后，与源文件逐条比对。

只读、可重跑。在仓库根目录（``bjt-agent/``）运行：

    PYTHONPATH=. python -m backend.scripts.blind_check_official_verify [--library 目录] [--schema 文件]

核对项（装载结果与源文件不一致，退出码 1；官方方案库装载不出来，退出码 2）：

1. 库里的方案数 = 装载的 + 被排除的（每条排除都有原因）；方案 id 全库唯一；
2. 每条方案「表内行数 = 可导入 + 未导入」，表里的第 N 行就是清单里的第 N 行（两边不重叠、不遗漏）；
3. 可导入的行：``raw`` 逐行等于 md 检查项表；等级一律是废标项（``level=fatal``、``level_source=scheme``，没有备注、
   没有逐行的等级依据——官方方案的检查项不分等级）；机器值按表里的「要求」重新规范化得出来、与装载时一致；
   提交形态装进 ``SchemeStartRequest`` 不报错（一次检查最多 300 条、没有重复的检测项）；
4. 未导入的行逐行有出处：对不上目录 / 同一检测项两行取值不同 ↔ JSON ``unmapped_items``；
   取值无法规范化 ↔ JSON ``value_gaps``；要求留空 ↔ 表里「要求」为空；「等级」列写了别的内容 ↔ 表里那一格不是空、也不是「废标项」；
   反过来，JSON 登记的每一条 ``unmapped_items`` / ``value_gaps`` 也都对应到一行未导入。
   只对得上旧口径字段的行（``legacy_item``）采集时对得上目录、JSON 里本来就不登记，只计数；
5. 被排除的方案：采集状态不可用，或表里每一行都导入不了。

输出：装载 / 排除的方案数（原因）、各分类计数（未导入原因、等级、引文对法）、逐省一行、全部不一致。
官方方案库**自身**的登记漂移（md 表的「要求」在 JSON ``unmapped_items`` 登记之后被改写、或 JSON 漏登记）
单独列出：它不是装载的问题，但默认也判核对未通过（退出码 1），修订 JSON 后重跑即通过；加 ``--allow-drift`` 则只报告。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from backend.schemas.blind_check_scheme import MAX_ITEMS, SchemeStartRequest
from backend.services import blind_check_official_schemes as m
from backend.services.blind_check_catalog import build_label_index, load_schema, schema_specs
from backend.services.blind_check_rules_md import parse_rules_markdown
from backend.services.blind_check_scheme_catalog import build_catalog
from backend.services.blind_check_values import FATAL, normalize_level, normalize_requirement

# 未导入原因 → JSON 里的登记处。只对得上旧口径字段的行（legacy_item）采集时对得上目录，JSON 里本来就不登记
_IN_UNMAPPED_ITEMS = (m.UNMAPPED, m.CONFLICT)
_IN_VALUE_GAPS = (m.VALUE_GAP,)
# 服务自己判定的原因（源文件里没有另外登记）
_JUDGED_BY_SERVICE = (m.LEGACY_ITEM, m.EMPTY, m.BAD_LEVEL, m.DUPLICATE, m.TOO_LONG, m.LIMIT)


def _sources(directory: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """``sources/<省>.json`` → {(省, 方案 id): 方案元数据}。"""
    registered: dict[tuple[str, str], dict[str, Any]] = {}
    for path in sorted((directory / "sources").glob("*.json")):
        for scheme in json.loads(path.read_text(encoding="utf-8")).get("schemes", []):
            registered[(path.stem, str(scheme.get("id")))] = scheme
    return registered


def _tables(directory: Path) -> dict[tuple[str, str], Any]:
    """``rules_md/<省>.md`` → {(省, 方案 id): 检查项表}。"""
    tables: dict[tuple[str, str], Any] = {}
    for path in sorted((directory / "rules_md").glob("*.md")):
        for table in parse_rules_markdown(path.read_text(encoding="utf-8"), path.stem):
            tables[(path.stem, table.scheme_id)] = table
    return tables


def check_items(scheme_id: str, items: list[m.OfficialItem], table: Any, catalog: Any, specs: dict, problems: list[str]) -> None:
    """第 2、3 项：可导入的行与 md 表逐行相等。"""
    placed = {item.row: item for item in items}
    for index, rule in enumerate(table.items, start=1):
        item = placed.get(index)
        if item is None:
            continue
        check = item.check
        if check.raw != rule.value:
            problems.append(f"{scheme_id} 第 {index} 行：raw「{check.raw}」≠ 表里「{rule.value}」")
        entry = catalog.get(check.group_key, check.item_key)
        if entry is None:
            problems.append(f"{scheme_id} 第 {index} 行：{check.group_key}.{check.item_key} 不在检测项目录里")
            continue
        # 官方方案的检查项不分等级：一律废标项、来源 scheme、没有备注、出处里没有等级依据
        if (check.level, check.level_source, check.note) != (FATAL, m.SCHEME, None) or hasattr(check.source, "level_basis"):
            problems.append(
                f"{scheme_id} 第 {index} 行：官方方案的检查项应一律按废标项计（{FATAL}/{m.SCHEME}，无备注、无逐行等级依据），"
                f"实际是 {check.level}/{check.level_source}"
            )
        normalized = normalize_requirement(specs[(check.group_key, check.item_key)], rule.value)
        if not normalized.ok or normalized.value != check.value or normalized.display != check.display:
            problems.append(f"{scheme_id} 第 {index} 行：机器值 {check.value!r} 与按表里要求重新规范化的 {normalized.value!r} 不一致")
        if check.source.kind != "official" or check.source.scheme_id != scheme_id or not check.enabled:
            problems.append(f"{scheme_id} 第 {index} 行：出处或启用状态不对（{check.source.model_dump()}，enabled={check.enabled}）")


def check_skipped(scheme_id: str, skipped: list[m.SkippedRow], meta: dict[str, Any], problems: list[str], drift: list[str]) -> None:
    """第 4 项：未导入的行逐行对得上 JSON 的登记；JSON 的登记逐条对得上一行未导入。

    装载与源文件对不上（这一行按原因就该在 JSON 里、却连「分组 + 检测项」都找不到）记进 ``problems``；
    库自己的登记与 md 表对不上（md 的「要求」在登记之后被改写、或 JSON 漏登记）记进 ``drift``——那是官方方案库
    要修订的地方，不是装载的问题。
    """
    unmapped: dict[tuple[str, str, str], str] = {
        (str(item.get("group") or ""), str(item.get("label") or ""), str(item.get("value") or "")): str(item.get("reason") or "")
        for item in meta.get("unmapped_items") or [] if isinstance(item, dict)
    }
    gaps = {(str(item.get("item") or ""), str(item.get("value") or "")) for item in meta.get("value_gaps") or [] if isinstance(item, dict)}
    labels_registered = {(group, label): value for group, label, value in unmapped}
    seen_unmapped: set[tuple[str, str, str]] = set()
    seen_gaps: set[tuple[str, str]] = set()
    seen_labels: set[tuple[str, str]] = set()
    for row in skipped:
        triple = (row.group, row.label, row.value)
        gap = (f"{row.group} | {row.label}", row.value)
        if row.reason in _IN_UNMAPPED_ITEMS:
            seen_labels.add((row.group, row.label))
            if triple in unmapped:
                seen_unmapped.add(triple)
            elif (row.group, row.label) in labels_registered:
                drift.append(
                    f"{scheme_id} 第 {row.row} 行「{row.group} | {row.label}」：md 表的要求是「{row.value}」，"
                    f"JSON 的 unmapped_items 登记的是「{labels_registered[(row.group, row.label)]}」"
                )
            else:
                drift.append(f"{scheme_id} 第 {row.row} 行「{row.group} | {row.label} | {row.value}」（{row.reason}）：JSON 的 unmapped_items 里没有登记这一行")
        elif row.reason in _IN_VALUE_GAPS:
            if gap in gaps:
                seen_gaps.add(gap)
            else:
                problems.append(f"{scheme_id} 第 {row.row} 行（{row.reason}）：不在 JSON 的 value_gaps 里：{gap}")
        elif row.reason == m.EMPTY:
            if row.value:
                problems.append(f"{scheme_id} 第 {row.row} 行记为要求留空，表里的要求是「{row.value}」")
        elif row.reason == m.BAD_LEVEL:
            if not row.level or normalize_level(row.level) == FATAL:
                problems.append(f"{scheme_id} 第 {row.row} 行记为「等级」列写了别的内容，表里那一格是「{row.level}」")
        elif row.reason not in _JUDGED_BY_SERVICE:
            problems.append(f"{scheme_id} 第 {row.row} 行：不认识的原因 {row.reason}")
    for triple in sorted(unmapped.keys() - seen_unmapped):
        if (triple[0], triple[1]) not in seen_labels:
            problems.append(f"{scheme_id}：JSON 的 unmapped_items 里有一行没有对应的未导入行：{triple}")
    for gap in sorted(gaps - seen_gaps):
        problems.append(f"{scheme_id}：JSON 的 value_gaps 里有一行没有对应的未导入行：{gap}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="官方方案库装载核对（任务 09）")
    parser.add_argument("--library", default=str(m.LIBRARY_DIR), help="官方方案库目录（默认 docs/blind_check_rules）")
    parser.add_argument("--schema", default=str(m.SCHEMA_PATH), help="检测项目录定义文件")
    parser.add_argument(
        "--allow-drift", action="store_true",
        help="官方方案库自身的登记漂移（md 表的「要求」与 JSON unmapped_items 登记的写法不同、或 JSON 漏登记）只报告、不判失败",
    )
    args = parser.parse_args(argv)
    out = sys.stdout
    try:
        library = m.load_library(args.library, schema_path=args.schema)
    except m.OfficialSchemeLibraryError as exc:
        out.write(f"官方方案库装载失败：{exc}\n")
        return 2

    schema = load_schema(args.schema)
    catalog = build_catalog(schema)
    label_index = build_label_index(schema)
    specs = schema_specs(schema)
    fields = {(group, field["key"]): field for group, section in schema["rule_schema"].items() for field in section["fields"]}
    registered = _sources(library.directory)
    tables = _tables(library.directory)
    problems: list[str] = []
    drift: list[str] = []

    # 1. 方案数：库里的每一条要么装载、要么排除；id 全库唯一；md 与 JSON 的方案集合一致
    loaded = {(scheme.province, scheme.id): scheme for scheme in library.schemes}
    excluded = {(entry.province, entry.id): entry for entry in library.excluded}
    if len(loaded) != len(library.schemes) or len(excluded) != len(library.excluded):
        problems.append("方案 id 有重复（装载的或排除的方案里出现了同一个 (省, id)）")
    if set(loaded) & set(excluded):
        problems.append(f"同一条方案既装载又排除：{sorted(set(loaded) & set(excluded))}")
    if set(loaded) | set(excluded) != set(registered):
        problems.append(f"库里有 {len(registered)} 条方案，装载 {len(loaded)} 条 + 排除 {len(excluded)} 条对不上")
    if set(registered) != set(tables):
        problems.append(f"rules_md 与 sources JSON 的方案集合不一致：只在 JSON 里 {sorted(set(registered) - set(tables))}，只在 md 里 {sorted(set(tables) - set(registered))}")

    reasons: Counter = Counter()
    levels: Counter = Counter()
    quote_match: Counter = Counter()
    excluded_status: Counter = Counter()
    excluded_why: Counter = Counter()
    per_province: dict[str, Counter] = {}
    rows_total = rows_imported = rows_skipped = 0

    for key in sorted(registered, key=lambda pair: (pair[0], m._scheme_sort_key(pair[1]))):
        province, scheme_id = key
        table = tables.get(key)
        if table is None:
            continue  # 上面已经报过
        meta, counts = registered[key], per_province.setdefault(province, Counter())
        counts["schemes"] += 1
        rows_total += len(table.items)
        counts["rows"] += len(table.items)
        if key in loaded:
            scheme = loaded[key]
            items, skipped = list(scheme.items), list(scheme.skipped)
            reasons.update(row.reason for row in skipped)
            levels.update((item.check.level, item.check.level_source) for item in items)
            quote_match.update(item.quote_match for item in items)
        else:
            entry = excluded[key]
            text = (library.directory / "rules_md" / f"{province}.md").read_text(encoding="utf-8")
            items, skipped = m.classify_rows(
                scheme_id, table, meta, catalog, label_index, specs, fields, m.parse_quote_lines(text).get(table.title, ())
            )
            if items:
                problems.append(f"{scheme_id} 被排除，但表里有 {len(items)} 行可以导入")
            excluded_status[entry.status] += 1
            excluded_why["采集状态不可用" if entry.status not in m.LOADABLE_STATUSES else "没有可导入的检查项"] += 1
            counts["excluded"] += 1
        rows_imported += len(items)
        rows_skipped += len(skipped)
        counts["imported"] += len(items)
        counts["skipped"] += len(skipped)

        # 2. 每一行都有去向
        placed = sorted([item.row for item in items] + [row.row for row in skipped])
        if placed != list(range(1, len(table.items) + 1)):
            problems.append(
                f"{scheme_id}：表内 {len(table.items)} 行，清单里 {len(placed)} 行（可导入 {len(items)} + 未导入 {len(skipped)}），行号对不上"
            )
        # 3、4. 逐行比对
        check_items(scheme_id, items, table, catalog, specs, problems)
        check_skipped(scheme_id, skipped, meta, problems, drift)
        if items:
            try:
                SchemeStartRequest(
                    document_id=uuid4(), name=scheme_id, source_kind="official", official_scheme_id=scheme_id,
                    items=[item.to_input() for item in items],
                )
            except ValidationError as exc:
                problems.append(f"{scheme_id}：检查项装不进 SchemeStartRequest：{exc.error_count()} 处")
            keys = [item.key for item in items]
            if len(keys) != len(set(keys)):
                problems.append(f"{scheme_id}：可导入的检查项里有重复的检测项")
            if len(items) > MAX_ITEMS:
                problems.append(f"{scheme_id}：可导入 {len(items)} 条，超过一次检查的上限 {MAX_ITEMS} 条")

    # 输出
    out.write(f"官方方案库：{library.directory}\n检测项目录：{args.schema}\n")
    out.write(
        f"方案：库里 {len(registered)} 条 = 装载 {len(loaded)} 条 + 排除 {len(excluded)} 条"
        f"（排除的按采集状态：{'、'.join(f'{name} {count}' for name, count in sorted(excluded_status.items()))}；"
        f"按原因：{'、'.join(f'{name} {count}' for name, count in sorted(excluded_why.items()))}）\n"
    )
    out.write(
        f"检查项表：{rows_total} 行 = 可导入 {rows_imported} + 未导入 {rows_skipped}"
        f"（其中被排除的方案里 {rows_total - sum(s.row_count for s in library.schemes)} 行）\n"
    )
    out.write("  未导入原因：" + "、".join(f"{reason} {count}" for reason, count in sorted(reasons.items())) + "\n")
    # 官方方案的检查项不分等级：可导入的行应当全是 fatal/scheme
    off_rule = {pair: count for pair, count in levels.items() if pair != (FATAL, m.SCHEME)}
    out.write(
        "  等级：检查项不分等级，一律按废标项计（"
        + "、".join(f"{level}/{source} {count}" for (level, source), count in sorted(levels.items()))
        + f"）；登记了原文后果句的方案 {sum(1 for scheme in library.schemes if scheme.level_basis)} 条\n"
    )
    for (level, source), count in sorted(off_rule.items()):
        problems.append(f"有 {count} 条检查项不是按废标项计的：{level}/{source}")
    out.write("  引文：" + "、".join(f"{kind} {count}" for kind, count in sorted(quote_match.items())) + "\n")
    out.write("逐省：\n")
    seq_of = {entry.province: entry.seq for entry in library.provinces}
    for province in sorted(per_province, key=lambda name: (seq_of.get(name, 999), name)):
        counts = per_province[province]
        detail = f"、排除 {counts['excluded']}" if counts["excluded"] else ""
        out.write(f"  {province}：方案 {counts['schemes']}{detail}，表 {counts['rows']} 行 = 可导入 {counts['imported']} + 未导入 {counts['skipped']}\n")
    if drift:
        out.write(f"官方方案库自身的登记与 md 表不一致（{len(drift)} 处；要修订官方方案库的 JSON，不是装载的问题）：\n")
        for line in drift:
            out.write(f"  - {line}\n")
    if problems:
        out.write(f"装载结果与源文件不一致（{len(problems)} 条）：\n")
        for problem in problems:
            out.write(f"  - {problem}\n")
        return 1
    if drift and not args.allow_drift:
        out.write("核对未通过：装载结果与源文件逐条一致，但官方方案库自身有登记漂移（见上）；修订 JSON 后重跑，或加 --allow-drift 只报告不判失败\n")
        return 1
    out.write("核对通过：装载结果与源文件逐条一致" + ("（官方方案库自身有登记漂移，已按 --allow-drift 只报告）" if drift else "") + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
