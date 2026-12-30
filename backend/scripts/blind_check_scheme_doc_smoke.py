"""暗标检查方案「上传要求文档解析」的真实冒烟脚本（doc/workspace/49-blind-check-web-scheme.md 任务 10）。

拿几份真实文件（暗标要求那几页、甚至整本招标文件）走一遍 ``services.blind_check_scheme_doc.parse_requirement_document``
（抽文字 → 定位暗标相关章节 → 分块交给粘贴解析 → 合并），打印规模、耗时与解析结果，用来人工核对定位与解析效果。

会真调模型（每一块一次），别拿来压测。**调用数有预算**：脚本先把每份文件的分块数算出来，合计超过 ``--budget``
（默认 12）就一份都不跑、直接退出——先用 ``--dry`` 看一眼计划调多少次，再决定跑哪几份。

用法（仓库根目录；文件路径当参数传，不要 cd 进下载目录）::

    python -I backend/scripts/blind_check_scheme_doc_smoke.py --dry A.pdf B.docx          # 不调模型：只看定位 / 分块 / 计划调用数
    python -I backend/scripts/blind_check_scheme_doc_smoke.py --budget 10 A.pdf B.docx     # 真调模型，合计不超过 10 次
    python -I backend/scripts/blind_check_scheme_doc_smoke.py --json 结果.json A.pdf       # 另存每块的模型原始输出
    python -I backend/scripts/blind_check_scheme_doc_smoke.py --replay 结果.json           # 不调模型：按存档重放（改了定位 / 合并代码后核对）
    加 --thinking 打开思考模式对比（默认与线上一致：关闭）

模型通道取 ``backend/.env``（``LLM_PROVIDER=tencent``），与任务 05 的冒烟脚本同一做法：直接建 LLM 客户端，
不过集群限流器、不记用量、不连数据库。``.env`` 里的模型下线时用 ``--model`` 临时覆盖，不改 ``.env``。

下载来的文件是不受信数据：脚本放仓库里、在仓库根目录运行、路径当参数传，Python 加 ``-I``。
输出里不打印任何密钥：出错信息里像密钥的串（sk-…、Bearer …、长 token）一律打码。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# 一次冒烟默认允许的模型调用总数（每块一次）
DEFAULT_BUDGET = 12


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="暗标检查方案「上传要求文档解析」冒烟")
    parser.add_argument("paths", nargs="*", help="文档路径（docx / pdf / txt）；当参数传，不要 cd 进文件所在目录")
    parser.add_argument("--dry", action="store_true", help="不调模型：只抽文字、定位、分块，报告计划调多少次模型")
    parser.add_argument("--budget", type=int, default=DEFAULT_BUDGET, help=f"本次允许的模型调用总数上限（默认 {DEFAULT_BUDGET}）；超出就一份都不跑")
    parser.add_argument("--model", help="临时覆盖 TENCENT_MODEL（不改 .env）")
    parser.add_argument("--thinking", action="store_true", help="打开思考模式（默认关闭，与线上一致）")
    parser.add_argument("--json", help="把每份文件的模型原始输出与解析结果另存为 JSON（供 --replay）")
    parser.add_argument("--replay", help="不调模型：按这个 JSON 存档里的模型原始输出重放一遍")
    parser.add_argument("--max-items", type=int, default=40, help="每份文件最多打印多少条检查项 / 未解析原句（默认 40）")
    args = parser.parse_args(argv)
    if not args.paths and not args.replay:
        parser.error("至少给一份文件路径，或用 --replay")
    if args.replay and args.dry:
        parser.error("--replay 与 --dry 不能同用")
    if args.budget < 0:
        parser.error("--budget 不能是负数")
    return args


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

# 输出前打码：OpenAI 风格的 key、Bearer 令牌、32 位以上的十六进制 / base64 串
_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_\-]{8,})|(Bearer\s+[A-Za-z0-9._\-]{8,})|(?<![A-Za-z0-9+\-/])([A-Fa-f0-9]{32,}|[A-Za-z0-9+\-_]{40,}={0,2})(?![A-Za-z0-9+\-/])")


def redact(text: str) -> str:
    """把文本里像密钥 / 令牌的串换成 ``***``（出错信息可能带回请求头或 URL 里的凭据）。"""

    def mask(match: re.Match[str]) -> str:
        whole = match.group(0)
        if whole.startswith("Bearer"):
            return "Bearer ***"
        return "***"

    return _SECRET_RE.sub(mask, text)


def digest(text: str) -> str:
    """一块原文的指纹：重放时按它找回当时模型的原始输出。"""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def seconds(value: float) -> str:
    return f"{value:.1f}s"


# ---------------------------------------------------------------------------
# 调模型：直接建客户端（不过限流器、不记用量）；重放：按存档返回当时的原始输出
# ---------------------------------------------------------------------------


class Recorder:
    """按生产同样的参数调模型，记下每一块的原始输出与耗时。"""

    def __init__(self, *, thinking: bool) -> None:
        self.thinking = thinking
        self.model = ""
        self.seconds: list[float] = []
        self.outputs: dict[str, str] = {}

    @property
    def calls(self) -> int:
        return len(self.seconds)

    async def __call__(self, messages: list[dict[str, str]]) -> str:
        from backend.services import blind_check_scheme_parse as parse_module
        from backend.services.llm_factory import create_llm_client

        started = time.monotonic()
        client = create_llm_client(timeout=parse_module.PARSE_CALL_TIMEOUT_SECONDS, thinking=self.thinking)
        self.model = client.model
        response = await client.generate(messages=parse_module._to_messages(messages))
        elapsed = time.monotonic() - started
        self.seconds.append(elapsed)
        usage = getattr(response, "usage", None)
        print(
            f"[model] {self.calls} {seconds(elapsed)} prompt_tokens={getattr(usage, 'prompt_tokens', '?')} "
            f"completion_tokens={getattr(usage, 'completion_tokens', '?')} 输入 {len(messages[1]['content'])} 字"
        )
        raw = getattr(response, "content", "") or ""
        self.outputs[digest(messages[1]["content"])] = raw
        return raw


class Replayer:
    """不调模型：按块原文的指纹，返回 ``--json`` 存档里当时的模型原始输出。"""

    def __init__(self, outputs: dict[str, str]) -> None:
        self.outputs = outputs
        self.calls = 0
        self.seconds: list[float] = []

    async def __call__(self, messages: list[dict[str, str]]) -> str:
        key = digest(messages[1]["content"])
        if key not in self.outputs:
            raise KeyError(f"存档里没有这一块的模型输出（原文改过或定位结果变了）：{messages[1]['content'][:60]!r}")
        self.calls += 1
        return self.outputs[key]


# ---------------------------------------------------------------------------
# 不调模型的摸底：抽文字 → 定位 → 分块，算出这份文件会调几次模型
# ---------------------------------------------------------------------------


def plan(path: Path) -> dict[str, Any]:
    """只跑不调模型的那几步。返回规模与计划调用数；读不了的文件记下原因。"""
    from backend.services import blind_check_scheme_doc as doc

    entry: dict[str, Any] = {"file": str(path), "name": path.name}
    started = time.monotonic()
    kind = path.suffix.lower().lstrip(".")
    try:
        document = doc.extract_document(path, kind)
        regions = doc.locate(document)
    except doc.SchemeDocumentError as exc:
        entry.update(rejected=exc.kind, message=str(exc), read_seconds=time.monotonic() - started)
        return entry
    entry["read_seconds"] = time.monotonic() - started
    candidates = [region for region in regions if doc._worth_parsing(document, region)]
    chunks = doc.build_chunks(document, candidates, doc.CHUNK_CHARS)
    kept, dropped = doc.pick_chunks(chunks, doc.MAX_CHUNKS)
    entry.update(
        kind=document.kind,
        units=document.unit_count,
        chars=document.chars,
        regions=[region.label(document) for region in regions],
        parsed_regions=[region.label(document) for region in candidates],
        chunks=len(chunks),
        calls=len(kept),
        truncated=bool(dropped),
    )
    return entry


def describe_plan(entry: dict[str, Any]) -> str:
    if "rejected" in entry:
        return f"{entry['name']}：读不了 [{entry['rejected']}] {entry['message']}"
    unit = "页" if entry["kind"] == "pdf" else "段"
    return (
        f"{entry['name']}：{entry['units']} {unit}｜{entry['chars']:,} 字符｜抽文字+定位 {seconds(entry['read_seconds'])}｜"
        f"定位 {len(entry['regions'])} 处（解析 {len(entry['parsed_regions'])} 处）｜计划调模型 {entry['calls']} 次"
        f"{'｜truncated' if entry['truncated'] else ''}"
    )


async def run_one(path: Path, generate: Any, catalog: Any, *, limit: int) -> dict[str, Any]:
    """一份文件走完整条流水线（抽文字 → 定位 → 分块 → 调模型 → 合并），打印结果，返回可存档的条目。"""
    from backend.services import blind_check_scheme_doc as doc

    print("\n" + "=" * 100)
    print(f"# {path.parent.name}/{path.name}（{path.stat().st_size / 1048576:.2f} MB）")
    started = time.monotonic()
    # 模型调用记录是几份文件共用的一份：只取这一份之后新增的那几条
    calls_before = getattr(generate, "calls", 0)
    entry: dict[str, Any] = {"file": str(path), "name": path.name}
    try:
        response = await doc.parse_requirement_document(
            path, kind=path.suffix.lower().lstrip("."), filename=path.name, generate=generate, catalog=catalog
        )
    except doc.SchemeDocumentError as exc:
        print(f"[读不了] {exc.kind}：{exc}")
        entry.update(rejected=exc.kind, message=str(exc), seconds=time.monotonic() - started)
        return entry
    except Exception as exc:  # noqa: BLE001 — 模型侧的任何失败都打出来，不带密钥
        message = redact(f"{type(exc).__name__}: {exc}")[:400]
        print(f"[出错] {message}")
        entry.update(
            error=message,
            seconds=time.monotonic() - started,
            calls=getattr(generate, "calls", 0) - calls_before,
            model_seconds=getattr(generate, "seconds", [])[calls_before:],
        )
        return entry
    model_seconds = getattr(generate, "seconds", [])[calls_before:]
    entry.update(
        seconds=time.monotonic() - started,
        calls=len(model_seconds),
        model_seconds=model_seconds,
        document=response.document.model_dump(mode="json"),
        items=[item.model_dump(mode="json") for item in response.items],
        unparsed=[sentence.model_dump(mode="json") for sentence in response.unparsed],
        notes=list(response.notes),
        requirement_chars=len(response.requirement_text),
    )
    print_report(response, model_seconds=model_seconds, limit=limit)
    return entry


def print_report(response: Any, *, model_seconds: list[float], limit: int) -> None:
    info = response.document
    size = f"{info.pages} 页" if info.kind == "pdf" else f"{info.paragraphs} 段"
    print(
        f"类型 {info.kind}｜{size}｜字符 {info.chars:,}｜定位 {len(info.regions)} 处"
        f"（解析 {sum(1 for region in info.regions if region.parsed)} 处）｜truncated={info.truncated}"
        f"｜定位到的原文 {len(response.requirement_text):,} 字"
    )
    if info.pages_without_text:
        print(f"没有文字层的页 {info.pages_without_text}（疑似扫描件={info.likely_scanned}）")
    for region in info.regions:
        print(f"   {'解析' if region.parsed else '跳过'} {region.label}｜字符 {region.chars}｜相关度 {region.relevance}")
    if model_seconds:
        print(f"模型调用 {len(model_seconds)} 次｜每次 {'、'.join(seconds(value) for value in model_seconds)}｜合计 {seconds(sum(model_seconds))}")
    print(f"----- 检查项 {len(response.items)} 条 -----")
    for item in response.items[:limit]:
        warnings = f"｜提示：{'；'.join(item.warnings)}" if item.warnings else ""
        note = f"｜说明：{item.note}" if item.note else ""
        print(
            f"{item.group_label}｜{item.label}｜raw={item.raw!r}｜→ {item.display}"
            f"｜{item.source.where}｜「{item.source.quote}」{note}{warnings}"
        )
    if len(response.items) > limit:
        print(f"   ……另有 {len(response.items) - limit} 条没打印（--max-items 调大）")
    print(f"----- 未解析 {len(response.unparsed)} 条 -----")
    for sentence in response.unparsed[:limit]:
        print(f"{sentence.where or '—'}｜{sentence.text}｜{sentence.reason}")
    if len(response.unparsed) > limit:
        print(f"   ……另有 {len(response.unparsed) - limit} 条没打印")
    if response.notes:
        print("----- 说明 -----")
        for note in response.notes:
            print(f"- {note}")


def print_summary(entries: list[dict[str, Any]]) -> None:
    """最后一页纸的汇总：文件 / 页或段 / 定位 / 分块 / 调用 / 检查项 / 未解析 / 耗时 / truncated。"""
    print("\n" + "=" * 100)
    print("===== 汇总 =====")
    print(f"{'文件':<30} {'类型':<5} {'页/段':>6} {'定位':>4} {'分块':>4} {'调用':>4} {'检查项':>6} {'未解析':>6} {'耗时':>8}  truncated")
    for entry in entries:
        info = entry.get("document")
        if not info:
            status = f"读不了[{entry['rejected']}]" if entry.get("rejected") else (entry.get("error") or "没有结果")
            print(f"{entry['name'][:28]:<30} {status}")
            continue
        units = info["pages"] if info["kind"] == "pdf" else info["paragraphs"]
        parsed = sum(1 for region in info["regions"] if region["parsed"])
        print(
            f"{entry['name'][:28]:<30} {info['kind']:<5} {units:>6} {len(info['regions']):>4} {parsed:>4} "
            f"{entry['calls']:>4} {len(entry['items']):>6} {len(entry['unparsed']):>6} {seconds(entry['seconds']):>8}  {info['truncated']}"
        )


# ---------------------------------------------------------------------------


async def run(args: argparse.Namespace) -> int:
    from backend.services.blind_check_scheme_catalog import load_catalog

    catalog = load_catalog()
    if args.replay:
        saved = json.loads(Path(args.replay).read_text(encoding="utf-8"))
        generate: Any = Replayer(saved.get("outputs", {}))
        paths = [Path(entry["file"]) for entry in saved.get("files", []) if Path(entry["file"]).is_file()]
        print(f"[replay] 按 {args.replay} 里存的模型输出重放（{len(generate.outputs)} 块），不调模型")
    else:
        paths = [Path(name) for name in args.paths]
        for path in paths:
            if not path.is_file():
                raise SystemExit(f"文件不存在：{path}")
        # 先把每份文件的分块数算出来：合计超过预算就一份都不跑
        plans = [plan(path) for path in paths]
        print("[plan] 不调模型的摸底：")
        for entry in plans:
            print("  " + describe_plan(entry))
        total = sum(entry.get("calls", 0) for entry in plans)
        print(f"[plan] 合计计划调模型 {total} 次（预算 {args.budget}）")
        if args.dry:
            return 0
        if total > args.budget:
            print("[stop] 计划调用数超过预算，一份都没跑：少给几份文件，或想清楚了再调大 --budget")
            return 2
        if args.model:
            import os

            os.environ["TENCENT_MODEL"] = args.model  # 环境变量优先于 .env；不动 .env 文件
        from backend.config import get_settings

        settings = get_settings()
        print(f"[settings] provider={settings.llm_provider} model={settings.tencent_model} thinking={args.thinking}")
        generate = Recorder(thinking=args.thinking)

    entries = [await run_one(path, generate, catalog, limit=args.max_items) for path in paths]
    print_summary(entries)
    if args.json:
        Path(args.json).write_text(
            json.dumps({"files": entries, "outputs": getattr(generate, "outputs", {})}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"[json] 已存到 {args.json}")
    return 1 if any("error" in entry for entry in entries) else 0


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(asyncio.run(run(parse_args())))


if __name__ == "__main__":
    main()
