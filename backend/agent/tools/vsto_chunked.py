"""Paragraph-range chunking for full-document VSTO scans (ADR-0003).

``word_check_text_style`` / ``word_check_paragraph_format`` walk every body
paragraph through Word COM, so their cost grows linearly with the document.  A
466-page bid document needs minutes for one call, which no fixed per-call
timeout can accommodate without also hiding a dead bridge for just as long.

This wrapper keeps the whole-document contract that the deterministic phase
and the LLM already rely on, but pays for it in bounded paragraph windows:

* one probe window measures the real per-paragraph cost on this machine, and
  every later window is sized to a ~25 s target;
* a window that fails is retried once at half size, then recorded as an
  explicit uncovered range instead of failing the whole dimension;
* results are merged back into the same shape VSTO returns (violations,
  coverage contract, echoed ``expected``), so echo verification and coverage
  reporting need no changes;
* an old plugin that ignores the range arguments echoes ``whole_document``
  on the first window, and the wrapper simply returns that as the result.
"""

from __future__ import annotations

import inspect
import json
import logging
import re
import time
from typing import Any, Callable

from backend.agent.tools.vsto_remote import VstoRemoteTool
from backend.utils.mini_agent_utils import setup_mini_agent_path

setup_mini_agent_path()

from mini_agent.tools.base import Tool, ToolResult  # noqa: E402

logger = logging.getLogger(__name__)

# 观测基线（2026-09-17 生产）：~1,500 段/30 s；不超过该规模的文档一次调用即可。
SINGLE_SHOT_MAX_PARAGRAPHS = 2000
PROBE_CHUNK_PARAGRAPHS = 800
MIN_CHUNK_PARAGRAPHS = 300
MAX_CHUNK_PARAGRAPHS = 4000
TARGET_CHUNK_SECONDS = 25.0
CHUNK_TIMEOUT_SECONDS = 120
MERGED_MAX_VIOLATIONS = 300
# 分块调用默认放开字符上限：窗口大小已经由段落数约束，插件内置的 25 万字符上限在大窗口上
# 会把一次完整扫描截成「仅覆盖前 250000 个字符」（生产 2026-12 实发 1 例）。取 schema 上限。
MAX_CHUNK_CHARACTERS = 1_000_000
_RANGE_KEYS = ("paragraph_start", "paragraph_end")
# 这些失败说明继续分块没有意义（文档变了 / 会话没了 / 任务取消 / 熔断）。
_FATAL_ERROR = re.compile(r"快照|文档已切换|文档已修改|会话已关闭|会话尚未|已取消|不再发起|no longer active|session")

# ---- 结果复用：同一维度集合已被一次全文扫描覆盖时，不再扫第二遍 --------------------
# 研判阶段模型常把确定性阶段已经全文扫过的工具换一组参数再调一遍（2026-12-22：一个任务
# 用「只查颜色」「只查字号」两组参数把 text_style 又扫了两遍，共 14 次调用约 7 分钟）。
# 工具的检查维度由参数决定，插件对缺省参数有内置默认值（BlindCheckTools.cs）：
PLUGIN_DEFAULT_FONT = "宋体"
PLUGIN_DEFAULT_SIZE_PT = 14.0
PLUGIN_DEFAULT_COLOR = (0, 0, 0)
PLUGIN_DEFAULT_LINE_RULE = "exactly"
# 维度 → 它会产生违规的 rule_id；插件无条件检查的规则单列（不随维度过滤）。
_DIMENSION_RULES: dict[str, dict[str, tuple[str, ...]]] = {
    "word_check_text_style": {
        "font": ("text.font",),
        "size": ("text.size",),
        "color": ("text.color",),
        "italic": ("text.italic",),
        "underline": ("text.underline",),
        "white_background": ("text.background",),
    },
    "word_check_paragraph_format": {
        "line_spacing": ("paragraph.line_spacing_rule", "paragraph.line_spacing"),
        "space": ("paragraph.space_before", "paragraph.space_after"),
    },
}
_ALWAYS_RULES: dict[str, tuple[str, ...]] = {"word_check_text_style": ("text.highlight",)}


def _comparable(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return tuple(_comparable(item) for item in value)
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    return str(value)


def _or_default(value: Any, default: Any) -> Any:
    return default if value is None else value


def _plugin_font(arguments: dict[str, Any]) -> str:
    return str(arguments.get("expected_font") or PLUGIN_DEFAULT_FONT)


def _dimension_signature(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
    """这次调用实际检查了哪些维度、各维度的期望值；不是分块工具返回 None。"""
    args = arguments or {}
    if tool_name == "word_check_text_style":
        font = _plugin_font(args)
        signature: dict[str, Any] = {
            "font": (_comparable(font), _comparable(args.get("expected_font_far_east") or font)),
            "size": _comparable(_or_default(args.get("expected_size_pt"), PLUGIN_DEFAULT_SIZE_PT)),
            "color": _comparable(_or_default(args.get("expected_color_rgb"), list(PLUGIN_DEFAULT_COLOR))),
        }
        if args.get("require_no_italic", True):
            signature["italic"] = True
        if args.get("require_no_underline", True):
            signature["underline"] = True
        if args.get("check_white_background", False):
            signature["white_background"] = True
        return signature
    if tool_name == "word_check_paragraph_format":
        signature = {}
        if args.get("check_line_spacing", True):
            signature["line_spacing"] = (
                _comparable(args.get("line_spacing_rule", PLUGIN_DEFAULT_LINE_RULE)),
                _comparable(args.get("line_spacing_pt")),
                _comparable(args.get("line_spacing_multiple")),
            )
        if args.get("check_space", True):
            signature["space"] = (
                _comparable(_or_default(args.get("space_before_pt"), 0.0)),
                _comparable(_or_default(args.get("space_after_pt"), 0.0)),
            )
        return signature
    return None


def _echo_for(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """按插件的回显规则（BuildBlindTextStyleResult / BuildBlindParagraphFormatResult）生成 expected。"""
    args = arguments or {}
    if tool_name == "word_check_text_style":
        font = _plugin_font(args)
        return {
            "font": font,
            "font_far_east": args.get("expected_font_far_east") or font,
            "size_pt": _comparable(_or_default(args.get("expected_size_pt"), PLUGIN_DEFAULT_SIZE_PT)),
            "color_rgb": list(_comparable(_or_default(args.get("expected_color_rgb"), list(PLUGIN_DEFAULT_COLOR)))),
            "no_italic": bool(args.get("require_no_italic", True)),
            "no_underline": bool(args.get("require_no_underline", True)),
            "white_background": bool(args.get("check_white_background", False)),
        }
    check_line = bool(args.get("check_line_spacing", True))
    check_space = bool(args.get("check_space", True))
    rule = str(args.get("line_spacing_rule") or PLUGIN_DEFAULT_LINE_RULE)
    points = args.get("line_spacing_pt")
    multiple = args.get("line_spacing_multiple")
    return {
        "check_line_spacing": check_line,
        "check_space": check_space,
        "space_before_pt": _comparable(_or_default(args.get("space_before_pt"), 0.0)) if check_space else None,
        "space_after_pt": _comparable(_or_default(args.get("space_after_pt"), 0.0)) if check_space else None,
        # 与 BlindExpectedLineSpacingRule 一致：any / 不认识的规则名不参与枚举比较，回显 null。
        "line_spacing_rule": rule if check_line and rule in {"exactly", "single", "multiple", "minimum"} else None,
        "line_spacing_pt": _comparable(points) if check_line and points is not None and float(points) > 0 else None,
        "line_spacing_multiple": (
            _comparable(multiple) if check_line and rule == "multiple" and multiple is not None and float(multiple) > 0 else None
        ),
    }


def _memo_key(arguments: dict[str, Any]) -> str:
    stable = {k: v for k, v in arguments.items() if k != "snapshot_id" and k not in _RANGE_KEYS}
    return json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


class ChunkedVstoTool(Tool):
    """Whole-document VSTO scan executed as bounded paragraph windows."""

    def __init__(
        self,
        *,
        inner: VstoRemoteTool,
        event_callback: Callable[[str, dict[str, Any]], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner
        self._event_callback = event_callback
        self._clock = clock
        self.total_paragraphs: int | None = None
        self.chunking_enabled = True
        self.chunk_timeout_seconds = CHUNK_TIMEOUT_SECONDS
        self._memo: dict[str, dict[str, Any]] = {}
        # 已完成的全文扫描：(维度签名, 结果)，供后续「维度是其子集」的调用复用。
        self._runs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        self.last_run: dict[str, Any] = {}

    # ---- Tool contract -------------------------------------------------
    @property
    def name(self) -> str:
        return self._inner.name

    @property
    def description(self) -> str:
        return self._inner.description

    @property
    def parameters(self) -> dict[str, Any]:
        # 模型看到的仍是“全文”工具：范围参数由本包装器内部决定，不暴露给模型。
        schema = self._inner.parameters
        properties = dict(schema.get("properties") or {})
        for key in _RANGE_KEYS:
            properties.pop(key, None)
        schema["properties"] = properties
        return schema

    @property
    def inner(self) -> VstoRemoteTool:
        return self._inner

    def configure(self, *, total_paragraphs: int | None, chunking_enabled: bool = True) -> None:
        self.total_paragraphs = int(total_paragraphs) if total_paragraphs else None
        self.chunking_enabled = bool(chunking_enabled)

    async def execute(self, **kwargs) -> ToolResult:
        return VstoRemoteTool.to_tool_result(await self.request_raw(kwargs))

    async def request_raw(self, arguments: dict[str, Any], *, use_cache: bool = True) -> dict[str, Any]:
        args = {k: v for k, v in dict(arguments or {}).items() if k not in _RANGE_KEYS}
        if self.name == "word_check_text_style":
            args.setdefault("max_characters", MAX_CHUNK_CHARACTERS)
        key = _memo_key(args)
        if use_cache and key in self._memo:
            cached = json.loads(json.dumps(self._memo[key]))
            cached["cached"] = True
            if not cached.get("success"):
                cached["error"] = "（本次检查已用相同参数调用过该工具，未再次执行）" + str(cached.get("error") or "")
            return cached
        reusable = self._reusable_run(args)
        if reusable is not None:
            self._memo[key] = json.loads(json.dumps(reusable))
            return reusable
        total = self.total_paragraphs
        if not self.chunking_enabled or not total or total <= SINGLE_SHOT_MAX_PARAGRAPHS:
            result = await self._inner.request_raw(args, use_cache=use_cache)
            self.last_run = {"mode": "single", "total_paragraphs": total}
        else:
            result = await self._run_chunked(args, total)
        self._memo[key] = json.loads(json.dumps({k: v for k, v in result.items() if k != "cached"}))
        signature = _dimension_signature(self.name, args)
        if signature is not None and result.get("success"):
            self._runs.append((signature, result))
        return result

    # ---- Reuse ----------------------------------------------------------
    def _reusable_run(self, args: dict[str, Any]) -> dict[str, Any] | None:
        """这次要查的维度某次全文扫描都查过（期望值相同）→ 用那次结果按维度过滤后返回。

        只复用没截断的全文结果；复用结果里只留本次维度（外加插件无条件检查的规则）的违规，
        expected 按本次参数回显，所以回显校验与研判都和真扫一遍一样。
        """
        signature = _dimension_signature(self.name, args)
        if signature is None:
            return None
        for previous_signature, previous in reversed(self._runs):
            if not all(key in previous_signature and previous_signature[key] == value for key, value in signature.items()):
                continue
            previous_data = previous.get("data") if isinstance(previous.get("data"), dict) else {}
            if previous_data.get("truncated") is True:
                continue
            data = json.loads(json.dumps(previous_data))
            allowed = set(_ALWAYS_RULES.get(self.name, ()))
            for dimension in signature:
                allowed.update(_DIMENSION_RULES[self.name][dimension])
            violations = [
                item
                for item in (data.get("violations") if isinstance(data.get("violations"), list) else [])
                if not isinstance(item, dict) or str(item.get("rule_id") or "") in allowed
            ]
            data["violations"] = violations
            data["violation_count"] = len(violations)
            data["expected"] = _echo_for(self.name, args)
            result = {
                "success": True,
                "data": data,
                "content": json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                "error": None,
                "snapshot_id": previous.get("snapshot_id"),
                "reused": True,
            }
            logger.info(
                "chunked tool %s reused an earlier whole-document scan instead of rescanning (dimensions: %s)",
                self.name,
                ",".join(signature),
            )
            return result
        return None

    # ---- Chunk loop ----------------------------------------------------
    async def _call(
        self, args: dict[str, Any], start: int, end: int, *, probe: bool = False
    ) -> tuple[dict[str, Any], float]:
        chunk_args = dict(args, paragraph_start=start, paragraph_end=end)
        # 首个窗口可能落在不认识范围参数的旧插件上（它会扫全文），所以按整篇文档的
        # 自适应超时等待；插件回显了范围之后，后续窗口才用短的分块超时。
        timeout = self.chunk_timeout_seconds
        if probe and self._inner.default_timeout_seconds:
            timeout = max(timeout, int(self._inner.default_timeout_seconds))
        began = self._clock()
        result = await self._inner.request_raw(chunk_args, timeout_seconds=timeout, use_cache=False)
        return result, max(0.0, self._clock() - began)

    async def _recover_late(self, result: dict[str, Any]) -> dict[str, Any] | None:
        if not result.get("expired") or not result.get("call_id"):
            return None
        broker = getattr(self._inner, "broker", None)
        fetch = getattr(broker, "fetch_late_result", None)
        if fetch is None:
            return None
        try:
            late = fetch(result.get("call_id"))
            if inspect.isawaitable(late):
                late = await late
        except Exception:
            logger.exception("late-result lookup failed for %s", self.name)
            return None
        return late if isinstance(late, dict) and late.get("success") else None

    @staticmethod
    def _is_fatal(result: dict[str, Any]) -> bool:
        if result.get("circuit_open"):
            return True
        return bool(_FATAL_ERROR.search(str(result.get("error") or "")))

    @staticmethod
    def _echoes_whole_document(data: dict[str, Any], requested_end: int, total: int) -> bool:
        scope = data.get("scope") if isinstance(data.get("scope"), dict) else {}
        if not scope:
            # 没有 scope 回显的插件版本不认识范围参数：结果按全文对待。
            return True
        if str(scope.get("kind") or "") == "whole_document":
            return True
        echoed_end = scope.get("paragraph_end")
        return isinstance(echoed_end, int) and requested_end < total and echoed_end >= total

    async def _emit_progress(self, *, checked: int, total: int, chunks: int, gaps: int) -> None:
        if self._event_callback is None:
            return
        try:
            outcome = self._event_callback(
                "vsto_tool_progress",
                {
                    "tool": self.name,
                    "checked_count": checked,
                    "cursor": checked,
                    "total": total,
                    "chunks": chunks,
                    "gaps": gaps,
                },
            )
            if inspect.isawaitable(outcome):
                await outcome
        except Exception:
            logger.exception("chunk progress callback failed for %s", self.name)

    async def _run_chunked(self, args: dict[str, Any], total: int) -> dict[str, Any]:
        cursor = 1
        chunk_size = min(PROBE_CHUNK_PARAGRAPHS, total)
        chunks: list[dict[str, Any]] = []
        gaps: list[tuple[int, int]] = []
        while cursor <= total:
            end = min(total, cursor + chunk_size - 1)
            probe = not chunks and not gaps
            result, elapsed = await self._call(args, cursor, end, probe=probe)
            if not result.get("success"):
                if self._is_fatal(result):
                    self.last_run = {"mode": "chunked", "aborted": True, "chunks": len(chunks)}
                    return result
                late = await self._recover_late(result)
                if late is not None:
                    result = late
                else:
                    retry_size = max(MIN_CHUNK_PARAGRAPHS, chunk_size // 2)
                    end = min(total, cursor + retry_size - 1)
                    result, elapsed = await self._call(args, cursor, end, probe=probe)
                    if not result.get("success"):
                        if self._is_fatal(result) or probe:
                            # 首个窗口两次都失败：分不清是旧插件扫全文超时还是桥已失联，
                            # 继续逐窗口撞墙只会烧光预算，按整体失败返回交给上层降级。
                            self.last_run = {"mode": "chunked", "aborted": True, "chunks": len(chunks)}
                            return result
                        gaps.append((cursor, end))
                        cursor = end + 1
                        chunk_size = retry_size
                        await self._emit_progress(checked=end, total=total, chunks=len(chunks), gaps=len(gaps))
                        continue
                    chunk_size = retry_size
            data = result.get("data") if isinstance(result.get("data"), dict) else {}
            if not chunks and not gaps and self._echoes_whole_document(data, end, total):
                # 旧插件忽略范围参数并扫描了全文：这一次返回就是完整结果。
                self.last_run = {"mode": "legacy_whole_document", "total_paragraphs": total}
                return result
            chunks.append({"start": cursor, "end": end, "seconds": elapsed, "data": data})
            await self._emit_progress(checked=end, total=total, chunks=len(chunks), gaps=len(gaps))
            paragraphs = end - cursor + 1
            if elapsed > 0 and paragraphs > 0:
                per_paragraph = elapsed / paragraphs
                if per_paragraph > 0:
                    chunk_size = _clamp(int(TARGET_CHUNK_SECONDS / per_paragraph), MIN_CHUNK_PARAGRAPHS, MAX_CHUNK_PARAGRAPHS)
            cursor = end + 1
        merged = self._merge(chunks, gaps, total)
        self.last_run = {
            "mode": "chunked",
            "chunks": len(chunks),
            "gaps": gaps,
            "seconds": round(sum(item["seconds"] for item in chunks), 1),
            "total_paragraphs": total,
        }
        return merged

    # ---- Merge ---------------------------------------------------------
    def _merge(self, chunks: list[dict[str, Any]], gaps: list[tuple[int, int]], total: int) -> dict[str, Any]:
        if not chunks:
            reason = "；".join(f"第 {s}–{e} 段未能读取" for s, e in gaps) or "没有任何段落范围被成功读取"
            return {"success": False, "data": {}, "content": "", "error": f"Word 全文扫描未能完成：{reason}"}
        first = chunks[0]["data"]
        merged: dict[str, Any] = {k: v for k, v in first.items() if k not in {"violations", "unknown_reasons"}}
        violations: list[Any] = []
        reasons: list[str] = []
        checked_count = 0
        checked_characters = 0
        checked_paragraphs = 0
        violation_count = 0
        complete = True
        truncated = False
        for chunk in chunks:
            data = chunk["data"]
            items = data.get("violations") if isinstance(data.get("violations"), list) else []
            violations.extend(items)
            for reason in data.get("unknown_reasons") or []:
                text = str(reason)
                if text and text not in reasons:
                    reasons.append(text)
            checked_count += _int(data.get("checked_count"))
            checked_characters += _int(data.get("checked_characters"))
            checked_paragraphs += _int(data.get("checked_paragraphs"))
            violation_count += _int(data.get("violation_count"), fallback=len(items))
            if str(data.get("coverage") or "partial") != "complete":
                complete = False
            if data.get("truncated") is True:
                truncated = True
        for start, end in gaps:
            complete = False
            reasons.append(f"第 {start}–{end} 段未能读取（Word 工具调用未成功），该范围未检查")
        if len(violations) > MERGED_MAX_VIOLATIONS:
            violations = violations[:MERGED_MAX_VIOLATIONS]
            truncated = True
            reasons.append(f"违规条目超过 {MERGED_MAX_VIOLATIONS} 条，仅保留前 {MERGED_MAX_VIOLATIONS} 条明细")
        merged.update(
            {
                "violations": violations,
                "unknown_reasons": reasons,
                "checked_count": checked_count,
                "violation_count": violation_count,
                "coverage": "complete" if complete else "partial",
                "truncated": truncated,
                "scope": {
                    "kind": "whole_document",
                    "paragraph_start": 1,
                    "paragraph_end": total,
                    "document_paragraph_count": total,
                    "scope_complete": not gaps,
                    "chunks": len(chunks),
                    "uncovered_ranges": [[s, e] for s, e in gaps],
                },
            }
        )
        if checked_characters:
            merged["checked_characters"] = checked_characters
        if checked_paragraphs:
            merged["checked_paragraphs"] = checked_paragraphs
        return {
            "success": True,
            "data": merged,
            "content": json.dumps(merged, ensure_ascii=False, separators=(",", ":")),
            "error": None,
            "snapshot_id": first.get("snapshot_id"),
        }


def _int(value: Any, fallback: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return fallback
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return fallback
