"""列出检测项目录全部检测项：分组、key、名称、类型、支持方式、引擎是否已实现。

只读。在仓库根目录运行：PYTHONPATH=. python -m backend.scripts.blind_check_catalog_status
输出为制表符分隔（已实现的行首标「已实现」），各分组末尾与文末有计数；
分工表见 sales 的 doc/workspace/49-blind-check-web-scheme.md §4.10。
"""
from __future__ import annotations

import sys
from collections import defaultdict

from backend.services.blind_check_catalog import (
    build_catalog_rows,
    classify_support_mode,
    load_schema,
)
from backend.services.blind_check_engine.registry import implemented_keys

rows = build_catalog_rows(load_schema())
done = set(implemented_keys())
by_group: dict[str, list[dict]] = defaultdict(list)
for row in rows:
    by_group[row["group_label"] if "group_label" in row else row.get("group_key")].append(row)

out = sys.stdout
if rows:
    out.write("# row keys: " + ", ".join(sorted(rows[0])) + "\n")
total = len(rows)
done_total = 0


def _first_option(options) -> str:
    if not isinstance(options, list) or not options:
        return ""
    first = options[0]
    if isinstance(first, (list, tuple)) and first:
        return "=".join(str(part) for part in first[:2])
    return str(first)


for group in by_group:
    items = by_group[group]
    n_done = 0
    out.write(f"## {group}（{len(items)} 项）\n")
    for row in items:
        key = (row["group_key"], row["item_key"])
        flag = "已实现" if key in done else ""
        n_done += 1 if key in done else 0
        out.write(
            "\t".join(
                [
                    flag,
                    row["group_key"],
                    row["item_key"],
                    row.get("label") or row.get("name") or "",
                    row.get("field_type") or row.get("type") or "",
                    row.get("support_mode") or classify_support_mode(row["item_key"]),
                    _first_option(row.get("options")),
                ]
            )
            + "\n"
        )
    done_total += n_done
    out.write(f"-- 已实现 {n_done} / {len(items)}\n\n")
out.write(f"# 合计 {total} 项，引擎已实现 {done_total} 项\n")
out.write(f"# implemented keys: {sorted(done)}\n")
