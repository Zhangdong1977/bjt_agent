"""暗标检查方案「粘贴要求解析」的真实冒烟脚本（doc/workspace/49-blind-check-web-scheme.md 任务 05）。

拿一段暗标要求调一次解析（``services.blind_check_scheme_parse.parse_requirement``），打印解析结果，
用来人工核对提示词效果。会真调模型，别拿来压测。

用法（仓库根目录）::

    python -m backend.scripts.blind_check_scheme_smoke                        # 内置样例
    python -m backend.scripts.blind_check_scheme_smoke --text-file 要求.txt   # 文件里的一段要求
    python -m backend.scripts.blind_check_scheme_smoke --text "正文采用宋体小四号字……"
    python -m backend.scripts.blind_check_scheme_smoke --province 贵州 --scheme 06-1   # 官方方案库一条方案的招标原文 + 准确率
    python -m backend.scripts.blind_check_scheme_smoke --accuracy              # 默认 5 条方案的准确率
    python -m backend.scripts.blind_check_scheme_smoke --replay 结果.json      # 不调模型：按当前代码重新整理存档里的模型输出
    加 --thinking 打开思考模式对比（默认与线上一致：关闭）；--json 结果.js 把结构化结果存档

模型通道取 ``backend/.env``（``LLM_PROVIDER=tencent``）。``.env`` 里的模型已下线时用环境变量临时
覆盖，不改 ``.env``::

    TENCENT_MODEL=deepseek/deepseek-flash python -m backend.scripts.blind_check_scheme_smoke
    python -m backend.scripts.blind_check_scheme_smoke --model deepseek/deepseek-flash   # 等价

不连数据库、不连 Redis：直接建 LLM 客户端调一次，不过集群限流器、不记用量（没有用量上下文）。
``--replay`` 连模型也不调：改了提示词之外的代码（核对 / 定级 / 查漏）之后，拿 ``--json`` 存档重放一遍，
结果应当不变——省额度，也不引入模型输出的随机性。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
RULES_MD_DIR = REPO_ROOT / "docs" / "blind_check_rules" / "rules_md"
# --accuracy 默认跑的 5 条方案：(省份文件名, 方案 id)。挑的是检查项表与招标原文都完整的：
# 省级通知、格式要求、大表、引文最多的一条范本。
DEFAULT_ACCURACY_TARGETS: tuple[tuple[str, str], ...] = (
    ("贵州", "06-1"),
    ("贵州", "06-2"),
    ("内蒙古", "16-1"),
    ("黑龙江", "09-2"),
    ("河南", "08-1"),
)

SAMPLE_TEXT = """技术标（暗标）编制要求：
1. 采用A4纸张，页边距上2.5cm、下2.5cm、左3cm、右2.5cm，页眉页脚边距1.5cm。
2. 正文采用宋体小四号字，行距固定值25磅，首行缩进2字符，两端对齐。
3. 一级标题黑体三号，二级标题楷体四号，三级及以上标题与正文相同。
4. 表格内文字采用宋体五号，表题居中。
5. 不得出现投标人名称、标识、人员姓名等可识别投标人身份的信息，不得出现页码、页眉页脚。
6. 建议图表采用黑白两色，总页数不超过100页。
违反第5项要求的，其投标作无效标处理；其余各项不符合的，每处扣0.5分。"""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="暗标检查方案「粘贴要求解析」冒烟")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--text", help="直接给一段要求原文")
    source.add_argument("--text-file", help="从文件读要求原文（UTF-8）")
    source.add_argument("--province", help="官方方案库的省份文件名（如 贵州），配 --scheme")
    parser.add_argument("--scheme", help="--province 下的方案 id（如 06-1）")
    parser.add_argument("--accuracy", action="store_true", help="跑默认 5 条方案的准确率")
    parser.add_argument("--replay", help="不调模型：把 --json 存档里的模型原始输出按当前代码重新整理一遍")
    parser.add_argument("--model", help="临时覆盖 TENCENT_MODEL（不改 .env）")
    parser.add_argument("--thinking", action="store_true", help="打开思考模式（默认关闭，与线上一致）")
    parser.add_argument("--json", help="把结构化结果另存为 JSON 文件")
    parser.add_argument("--full-output", action="store_true", help="打印模型的原始输出")
    args = parser.parse_args(argv)
    if args.accuracy and (args.province or args.scheme):
        parser.error("--accuracy 与 --province / --scheme 不能同用")
    if args.replay and (args.accuracy or args.province or args.scheme or args.text or args.text_file):
        parser.error("--replay 只吃 --json 存档，不与来源参数同用")
    if bool(args.province) != bool(args.scheme):
        parser.error("--province 与 --scheme 要一起给")
    return args


# ---------------------------------------------------------------------------
# 官方方案库：取一条方案的「招标原文」与人工整理的检查项表
# ---------------------------------------------------------------------------

# 引文行「【位置】原文」的位置前缀；采集者在行尾加的「〔注：…〕」
_POSITION_PREFIX_RE = re.compile(r"^【[^】]*】\s*")
_COLLECTOR_NOTE_RE = re.compile(r"〔注：[^〕]*〕\s*$")


def load_scheme(province: str, scheme_id: str) -> tuple[str, list[str], list[Any]]:
    """返回 (方案标题, 招标原文各条引文, 人工检查项表的行)。"""
    from backend.services.blind_check_rules_md import RuleItem, parse_rules_markdown

    path = RULES_MD_DIR / f"{province}.md"
    if not path.exists():
        raise SystemExit(f"官方方案库里还没有 {path}")
    text = path.read_text(encoding="utf-8")
    tables = parse_rules_markdown(text, province)
    table = next((table for table in tables if table.title.split(" ", 1)[0] == scheme_id), None)
    if table is None:
        raise SystemExit(f"{path.name} 里没有方案 {scheme_id}；现有：{[table.title for table in tables]}")
    quotes: list[str] = []
    inside = False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line[3:].strip().split(" ", 1)[0] == scheme_id
            continue
        if inside and line.startswith("> "):
            quote = _COLLECTOR_NOTE_RE.sub("", _POSITION_PREFIX_RE.sub("", line[2:])).strip()
            if quote:
                quotes.append(quote)
    return table.title, quotes, list[RuleItem](table.items)


def scheme_input_text(quotes: list[str]) -> str:
    """粘贴输入 = 各条引文按行拼接（用户粘贴的是原文，不会有「> 【位置】」标记）。"""
    return "\n".join(quotes)


# ---------------------------------------------------------------------------
# 调模型：直接建客户端（不过限流器、不记用量）
# ---------------------------------------------------------------------------


class _Recorder:
    """按生产同样的参数调一次模型，并记下原始输出（供 --full-output / 存档）。"""

    def __init__(self, *, thinking: bool):
        self.thinking = thinking
        self.raw = ""

    async def __call__(self, messages: list[dict[str, str]]) -> str:
        from backend.services import blind_check_scheme_parse as parse_module
        from backend.services.llm_factory import create_llm_client

        started = time.monotonic()
        client = create_llm_client(timeout=parse_module.PARSE_CALL_TIMEOUT_SECONDS, thinking=self.thinking)
        response = await client.generate(messages=parse_module._to_messages(messages))
        usage = getattr(response, "usage", None)
        print(
            f"[model] {client.model} thinking={self.thinking} {time.monotonic() - started:.1f}s "
            f"prompt_tokens={getattr(usage, 'prompt_tokens', '?')} completion_tokens={getattr(usage, 'completion_tokens', '?')}"
        )
        self.raw = getattr(response, "content", "") or ""
        return self.raw


# ---------------------------------------------------------------------------
# 打印与准确率
# ---------------------------------------------------------------------------


def print_result(result: Any, *, full_output: bool = False, raw: str = "") -> None:
    if full_output and raw:
        print("----- 模型原始输出 -----")
        print(raw)
    print(f"----- 检查项 {len(result.items)} 条 -----")
    for item in result.items:
        warnings = f"｜提示：{'；'.join(item.warnings)}" if item.warnings else ""
        note = f"｜说明：{item.note}" if item.note else ""
        print(
            f"{item.group_label}｜{item.label}｜raw={item.raw!r}｜→ {item.display}"
            f"｜{item.source.where}｜「{item.source.quote}」{note}{warnings}"
        )
    print(f"----- 未解析 {len(result.unparsed)} 条 -----")
    for sentence in result.unparsed:
        print(f"{sentence.where or '—'}｜{sentence.text}｜{sentence.reason}")
    if result.notes:
        print("----- 说明 -----")
        for note in result.notes:
            print(f"- {note}")


def _value_key(value: Any, inherit_from: Any) -> str:
    return json.dumps([value, list(inherit_from) if inherit_from else None], ensure_ascii=False, sort_keys=True)


def accuracy(manual_rows: list[Any], result: Any, catalog: Any) -> dict[str, Any]:
    """解析结果 vs 人工整理的检查项表。

    人工表的每一行先过一遍目录与取值规范化（对不上目录、取值规范不了的单列，不参与命中率），
    再按「检测项 + 规范化后的取值」比对：对上 / 取值不同 / 漏；解析结果里人工表没有的记「多出」。
    检查项不分等级（一律按废标项计），不比对等级。
    """
    from backend.services.blind_check_values import normalize_requirement

    parsed = {(item.group_key, item.item_key): item for item in result.items}
    report: dict[str, Any] = {
        "comparable": 0,
        "hit": [],
        "value_differs": [],
        "missed": [],
        "extra": [],
        "unmapped": [],
        "unnormalizable": [],
    }
    manual_keys: set[tuple[str, str]] = set()
    for row in manual_rows:
        entry = catalog.resolve(row.group, row.label)
        if entry is None:
            report["unmapped"].append(f"{row.group}｜{row.label}｜{row.value}")
            continue
        manual_keys.add(entry.key)
        normalized = normalize_requirement(entry.spec, row.value)
        if not normalized.ok:
            report["unnormalizable"].append(f"{entry.name}｜{row.value}｜{normalized.error}")
            continue
        report["comparable"] += 1
        item = parsed.get(entry.key)
        if item is None:
            report["missed"].append(f"{entry.name}｜{row.value}")
            continue
        if _value_key(normalized.value, normalized.inherit_from) != _value_key(item.value, item.inherit_from):
            report["value_differs"].append(
                f"{entry.name}｜人工 {row.value}（{normalized.display}）/ 解析 {item.raw}（{item.display}）"
            )
            continue
        report["hit"].append(entry.name)
    for key, item in parsed.items():
        if key not in manual_keys:
            report["extra"].append(f"{item.group_label}｜{item.label}｜{item.raw}｜「{item.source.quote}」")
    return report


def print_accuracy(title: str, report: dict[str, Any], quotes_count: int) -> None:
    comparable = report["comparable"]
    rate = f"{len(report['hit']) / comparable:.0%}" if comparable else "—"
    print(
        f"\n===== 准确率｜{title}｜输入 {quotes_count} 条引文 =====\n"
        f"人工检查项 {len(report['hit']) + len(report['value_differs']) + len(report['missed']) + len(report['unmapped']) + len(report['unnormalizable'])} 条，"
        f"其中可比对（对得上目录、取值可规范化）{comparable} 条\n"
        f"  对上 {len(report['hit'])}（命中率 {rate}）/ 取值不同 {len(report['value_differs'])} / 漏 {len(report['missed'])} / 解析多出 {len(report['extra'])}\n"
    )
    for name in ("unmapped", "unnormalizable", "value_differs", "missed", "extra"):
        if report[name]:
            print(f"  [{name}]")
            for line in report[name]:
                print(f"    - {line}")


# ---------------------------------------------------------------------------


def replay(args: argparse.Namespace, catalog: Any) -> int:
    """按当前代码重新整理 ``--json`` 存档里的模型原始输出（不调模型），结果另存到 ``--json`` 指定的文件。"""
    from backend.services import blind_check_scheme_parse as parse_module
    from backend.utils.llm_json import parse_json_object

    saved_entries = json.loads(Path(args.replay).read_text(encoding="utf-8"))
    replayed: list[dict[str, Any]] = []
    for entry in saved_entries:
        title = entry.get("title", "?")
        print("\n" + "=" * 100)
        print(f"# {title}（重放）")
        if not entry.get("raw_output") or entry.get("error"):
            print(f"[skip] 存档里这一条没有成功的模型输出{('：' + entry['error']) if entry.get('error') else ''}")
            continue
        text = entry.get("input_text")
        rows: list[Any] = []
        quotes_count = 0
        # 老存档没存输入文本：标题是「省份 方案id …」的从官方方案库重建
        province, _, rest = title.partition(" ")
        scheme_id, _, _ = rest.partition(" ")
        if not text and scheme_id and (RULES_MD_DIR / f"{province}.md").exists():
            _, quotes, rows = load_scheme(province, scheme_id)
            text = scheme_input_text(quotes)
            quotes_count = len(quotes)
        if not text:
            print("[skip] 存档里没有输入文本，标题也对不上官方方案库里的方案")
            continue
        data = parse_json_object(entry["raw_output"])
        if data is None:
            print("[skip] 模型原始输出不是 JSON 对象")
            continue
        result = parse_module.assemble_result(text, data, catalog)
        print_result(result, full_output=args.full_output, raw=entry["raw_output"])
        replayed_entry: dict[str, Any] = {
            "title": title,
            "input_text": text,
            "items": [item.model_dump(mode="json") for item in result.items],
            "unparsed": [sentence.model_dump(mode="json") for sentence in result.unparsed],
            "notes": result.notes,
            "raw_output": entry["raw_output"],
        }
        if rows:
            report = accuracy(rows, result, catalog)
            print_accuracy(f"{title} (replay)", report, quotes_count)
            replayed_entry["accuracy"] = report
        replayed.append(replayed_entry)
    if args.json:
        Path(args.json).write_text(json.dumps(replayed, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[json] 已存到 {args.json}")
    return 0


async def run(args: argparse.Namespace) -> int:
    if args.model:
        os.environ["TENCENT_MODEL"] = args.model  # 环境变量优先于 .env；不动 .env 文件
    from backend.config import get_settings
    from backend.services import blind_check_scheme_parse as parse_module
    from backend.services.blind_check_scheme_catalog import load_catalog

    settings = get_settings()
    print(f"[settings] provider={settings.llm_provider} model={settings.tencent_model} thinking={args.thinking}")
    catalog = load_catalog()
    if args.replay:
        return replay(args, catalog)
    recorder = _Recorder(thinking=args.thinking)
    # (标题, 输入文本, 人工检查项行, 引文条数)
    targets: list[tuple[str, str, list[Any], int]] = []
    if args.accuracy:
        for province, scheme_id in DEFAULT_ACCURACY_TARGETS:
            title, quotes, rows = load_scheme(province, scheme_id)
            targets.append((f"{province} {scheme_id} {title}", scheme_input_text(quotes), rows, len(quotes)))
    elif args.province:
        title, quotes, rows = load_scheme(args.province, args.scheme)
        targets.append((f"{args.province} {args.scheme} {title}", scheme_input_text(quotes), rows, len(quotes)))
    else:
        if args.text:
            text = args.text
        elif args.text_file:
            text = Path(args.text_file).read_text(encoding="utf-8")
        else:
            text = SAMPLE_TEXT
        targets.append(("粘贴文本" if text != SAMPLE_TEXT else "内置样例", text, [], 0))

    saved: list[dict[str, Any]] = []
    for title, text, rows, quotes_count in targets:
        print("\n" + "=" * 100)
        print(f"# {title}｜输入 {len(text)} 字")
        if not rows:
            print("----- 输入 -----")
            print(text)
        try:
            result = await parse_module.parse_requirement(text, generate=recorder, catalog=catalog)
        except parse_module.SchemeParseError as exc:
            print(f"[error] {exc.kind}: {exc}")
            if recorder.raw:
                print("----- 模型原始输出 -----")
                print(recorder.raw[:4000])
            saved.append({"title": title, "error": str(exc), "raw_output": recorder.raw})
            continue
        print_result(result, full_output=args.full_output, raw=recorder.raw)
        entry: dict[str, Any] = {
            "title": title,
            "input_text": text,
            "items": [item.model_dump(mode="json") for item in result.items],
            "unparsed": [sentence.model_dump(mode="json") for sentence in result.unparsed],
            "notes": result.notes,
            "raw_output": recorder.raw,
        }
        if rows:
            report = accuracy(rows, result, catalog)
            print_accuracy(title, report, quotes_count)
            entry["accuracy"] = report
        saved.append(entry)
    if args.json:
        Path(args.json).write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[json] 已存到 {args.json}")
    return 0


def main() -> None:
    sys.exit(asyncio.run(run(parse_args())))


if __name__ == "__main__":
    main()
