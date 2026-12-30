# -*- coding: utf-8 -*-
"""暗标检查「投标人名称」三项的真实模型冒烟（任务 19）。

对一份或多份 docx 真调模型跑「不允许出现投标人名称」「不允许汉字间夹带字母 / 符号暗号」（额外敏感关键词不调模型，
给了 ``--keywords`` 也一起跑），报告：材料规模、块数、每次调用的 token 与耗时、发现的线索（位置 / 摘录 / 类型 / 理由）、
覆盖说明。走的是引擎的正式路径（``runner.evaluate_model_item``：前置检查、回原文核对、折算结论都与线上一致）。

- **不连库、不碰共享 Redis**：模型请求绕过集群 TPM 限流器与用量落库（``call_model_once(rate_limit=False,
  record_usage=False)``）；没有用量上下文，也不会写用量表。线上流程这两样都是开着的。
- **调用次数有硬上限**（``--max-calls``，默认 10，所有文档合计）：超出的块按「模型研判未完成」处理，报告里照实体现。
- ``--plan`` 只统计不调模型（先看规模再决定怎么花调用次数）。

样本是不受信的下载文件：本脚本只把它们当 docx 读（zip + XML），不执行其中任何内容；用 ``python -I`` 运行，
不把样本目录放进 ``sys.path``，样本路径只当数据用。

用法（在仓库根目录运行；文档路径当参数传，不要 cd 进样本目录）::

    python -I backend/scripts/blind_check_engine_identity_smoke.py <docx> [<docx> ...] [选项]

    --max-calls 10        真调模型的总次数上限
    --max-chunks N        每个模型检查项最多研判几块（其余落「需人工确认」，用来看超上限时的覆盖说明）
    --chunk-chars N       每块的字符数上限（默认 6000）
    --keywords "甲、乙"    额外敏感关键词（给了就跑这一项）
    --only name|cipher    只跑其中一项
    --plan                只统计规模，不调模型
    --dump <文件>         把模型的原始回复追加写到这个文件（排查用）
    --show 20             每项最多打印几条违规记录
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:  # Windows 控制台不一定是 UTF-8：输出统一成 UTF-8，编不出的字符换成 ?
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover
        pass

MAX_FILE_BYTES = 200 * 1024 * 1024
STATUS_NAMES = {"passed": "通过", "failed": "不通过", "needs_confirmation": "需人工确认", "not_supported": "暂不支持",
                "not_applicable": "不适用", "skipped": "未检查"}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="暗标检查「投标人名称」三项 · 真实模型冒烟（不连库、不碰 Redis、调用次数有上限）")
    parser.add_argument("documents", nargs="+", type=Path, help="待检 docx（可多份）")
    parser.add_argument("--max-calls", type=int, default=10, help="真调模型的总次数上限（默认 10）")
    parser.add_argument("--max-chunks", type=int, default=None, help="每个模型检查项最多研判几块")
    parser.add_argument("--chunk-chars", type=int, default=None, help="每块的字符数上限")
    parser.add_argument("--keywords", default="", help="额外敏感关键词（顿号 / 逗号分隔）")
    parser.add_argument("--only", choices=("name", "cipher"), default=None, help="只跑其中一项")
    parser.add_argument("--plan", action="store_true", help="只统计规模，不调模型")
    parser.add_argument("--show", type=int, default=20, help="每项最多打印几条违规记录")
    parser.add_argument("--dump", default="", help="把模型的原始回复追加写到这个文件（排查用）")
    return parser.parse_args(argv)


def item_of(item_key: str, value, raw: str) -> SimpleNamespace:
    return SimpleNamespace(
        group_key="content", item_key=item_key, group_label="内容检查", label=item_key, raw=raw, value=value,
        display=raw, level="fatal", level_source="scheme", enabled=True,
    )


async def check_one(path: Path, args: argparse.Namespace, budget: dict) -> None:
    from backend.services.blind_check_docx.classify import classify_document
    from backend.services.blind_check_docx.loader import load_docx
    from backend.services.blind_check_engine import checks_identity as ci
    from backend.services.blind_check_engine import runner

    print("=" * 96)
    print("文档：%s（%s 字节）" % (path.name, format(path.stat().st_size, ",")))
    document = load_docx(str(path.resolve()))
    results = classify_document(document)
    if args.chunk_chars:
        ci.CHUNK_CHARS = args.chunk_chars
    if args.max_chunks:
        ci.MAX_CHUNKS = args.max_chunks
    units = ci.collect_units(document)
    properties = [unit for unit in units if unit.prop is not None]
    chunks, unseen = ci.plan_chunks(units)
    candidates = sum(len(ci.cipher_candidates(unit.text)) for unit in units)
    print(
        "  规模：正文 %d 段；材料 %d 处（文档属性 %d 项），共 %s 个字符；身份线索分 %d 块（%d 处看不到）；"
        "汉字间夹带字母 / 符号的候选 %d 处"
        % (len(document.paragraphs), len(units), len(properties), format(sum(len(unit.text) for unit in units), ","),
           len(chunks), len(unseen), candidates)
    )
    for unit in properties:
        print("    文档属性 %s：%s" % (unit.prop[2], unit.text[:60]))
    if args.plan:
        return

    async def call(messages: list[dict[str, str]]) -> str:
        if budget["used"] >= args.max_calls:
            raise ci.ModelCallFailed("冒烟脚本的调用预算（%d 次）已用完" % args.max_calls)
        reply = await ci.call_model_once(messages, rate_limit=False, record_usage=False)
        budget["used"] += 1
        budget["prompt"] += reply.prompt_tokens
        budget["completion"] += reply.completion_tokens
        budget["cached"] += reply.cached_tokens
        budget["replies"].append(reply)
        if args.dump:
            # 模型的原始回复落盘（只含模型看到的标签与它给的线索，不含任何配置）
            with open(args.dump, "a", encoding="utf-8") as handle:
                handle.write("### %s | 调用 %d | 用户消息末行数 %d\n%s\n\n" % (
                    path.name, budget["used"], messages[-1]["content"].count("\n") + 1, reply.content))
        print(
            "    调用 %d/%d：输入 %s token（缓存命中 %s）、输出 %s token、%.1f 秒"
            % (budget["used"], args.max_calls, format(reply.prompt_tokens, ","), format(reply.cached_tokens, ","),
               format(reply.completion_tokens, ","), reply.latency_ms / 1000)
        )
        return reply.content

    ci.call_identity_model = call  # 脚本内替换：绕过限流与用量落库，并统计 token

    wanted = ["no_bidder_name", "no_cipher_mark"] if args.only is None else [{"name": "no_bidder_name", "cipher": "no_cipher_mark"}[args.only]]
    items = [item_of(key, True, "是") for key in wanted]
    if args.keywords.strip():
        items.append(item_of("extra_keywords", ci.extra_keywords_of(args.keywords), args.keywords))
    events: list = []

    def publish(event_type: str, data: dict) -> None:
        events.append((event_type, data))

    for item in items:
        started = time.perf_counter()
        if item.item_key == "extra_keywords":
            judged = runner.evaluate_item(document, results, item, items=items, warnings=document.warnings)
        else:
            judged = await runner.evaluate_model_item(
                document, results, item, items=items, warnings=document.warnings, task_id="smoke", publish=publish
            )
        outcome = judged.outcome
        elapsed = time.perf_counter() - started
        print(
            "  %s·%s：%s，违规 %d 处，%.1f 秒｜%s"
            % (item.group_label, item.item_key, STATUS_NAMES.get(outcome.status, outcome.status), outcome.violation_count,
               elapsed, outcome.actual_summary)
        )
        print("    说明：%s" % (outcome.coverage_note or "—"))
        for violation in outcome.violations[: args.show]:
            where = violation.location_label or violation.story
            print("    · [%s] %s" % (where, (violation.excerpt or "")[:100]))
            print("      %s" % (violation.detail or "")[:220])
    progress = [data for kind, data in events if data.get("phase") == "model_checking"]
    print("  进度事件：%d 条 model_checking" % len(progress))


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    budget = {"used": 0, "prompt": 0, "completion": 0, "cached": 0, "replies": []}
    started = time.perf_counter()
    for path in args.documents:
        if not path.is_file() or path.suffix.lower() != ".docx":
            print("跳过（不是 .docx 文件）：%s" % path)
            continue
        if path.stat().st_size > MAX_FILE_BYTES:
            print("跳过（超过 %d MB）：%s" % (MAX_FILE_BYTES // (1024 * 1024), path))
            continue
        asyncio.run(check_one(path, args, budget))
    if not args.plan:
        print("=" * 96)
        print(
            "合计：真调模型 %d 次，输入 %s token（缓存命中 %s）、输出 %s token，总耗时 %.1f 秒"
            % (budget["used"], format(budget["prompt"], ","), format(budget["cached"], ","), format(budget["completion"], ","),
               time.perf_counter() - started)
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
