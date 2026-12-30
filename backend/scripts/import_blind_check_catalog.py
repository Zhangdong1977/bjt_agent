"""导入暗标检测项目录（doc/workspace/49-blind-check-web-scheme.md §4.1，任务 02）。

把检测项目录定义（官方方案库 ``docs/blind_check_rules/catalog/platform_rule_schema.json``）的 214 个
检测项写进 ``blind_check_item_catalog``：按 (group_key, item_key) 幂等，可重复执行。已有的行按最新定义
覆盖，但 **不动 ``implemented``**——已标「已实现」的检测项不会被打回 false；只有显式加
``--reset-implemented`` 才全部重置。须先执行迁移 055。

用法（仓库根目录）::

    python -m backend.scripts.import_blind_check_catalog --dry-run   # 只看目录统计，不写库
    python -m backend.scripts.import_blind_check_catalog
    python -m backend.scripts.import_blind_check_catalog --reset-implemented
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from pathlib import Path

from backend.models import async_session_factory
from backend.services.blind_check_catalog import (
    DEFAULT_SCHEMA_PATH,
    GROUP_LABELS,
    build_catalog_rows,
    load_schema,
    upsert_catalog_rows,
)


async def main() -> None:
    parser = argparse.ArgumentParser(description="导入暗标检测项目录（按 group_key + item_key 幂等，可重复执行）")
    parser.add_argument("--schema", default=str(DEFAULT_SCHEMA_PATH), help="检测项目录定义文件 platform_rule_schema.json 的路径")
    parser.add_argument("--dry-run", action="store_true", help="只构建并打印目录统计，不写库")
    parser.add_argument(
        "--reset-implemented", action="store_true", help="把全部检测项的 implemented 重置为 false（默认不动）"
    )
    args = parser.parse_args()

    rows = build_catalog_rows(load_schema(Path(args.schema)))
    _print_summary(rows)
    if args.dry_run:
        print("dry-run：未写库")
        return
    async with async_session_factory() as session:
        stats = await upsert_catalog_rows(session, rows, reset_implemented=args.reset_implemented)
    print(
        f"写库完成：新增 {stats['inserted']} 项、更新 {stats['updated']} 项；"
        f"库里有而模板库已没有的 {stats['stale']} 项未删除"
    )


def _print_summary(rows: list[dict]) -> None:
    by_group = Counter(row["group_key"] for row in rows)
    by_mode = Counter(row["support_mode"] for row in rows)
    print(f"检测项目录：{len(rows)} 项")
    for group_key, count in by_group.items():
        print(f"  {GROUP_LABELS.get(group_key, group_key)}（{group_key}）：{count}")
    for mode, count in sorted(by_mode.items(), key=lambda pair: -pair[1]):
        print(f"  支持方式 {mode}：{count}")


if __name__ == "__main__":
    asyncio.run(main())
