"""LLM 输出的 JSON 解析：容忍代码围栏与前后杂文，失败返回 None.

报告 Agent 与汇总层共用。模型没有 JSON 响应格式约束，输出里常带说明文字或
```json 围栏，这里统一做"截取最外层括号再解析"。
"""

from __future__ import annotations

import json
import re
from typing import Optional

_FENCE_RE = re.compile(r"```(?:json)?\s*(.+?)\s*```", re.DOTALL)


def _strip_to_brackets(content: str, open_ch: str, close_ch: str) -> str:
    text = (content or "").strip()
    m = _FENCE_RE.search(text)
    if m:
        text = m.group(1)
    start, end = text.find(open_ch), text.rfind(close_ch)
    if start >= 0 and end > start:
        text = text[start:end + 1]
    return text


def parse_json_object(content: Optional[str]) -> Optional[dict]:
    """解析 LLM 输出的 JSON 对象；不是对象或解析失败返回 None."""
    text = _strip_to_brackets(content or "", "{", "}")
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def parse_json_array(content: Optional[str]) -> Optional[list]:
    """解析 LLM 输出的 JSON 数组；不是数组或解析失败返回 None."""
    text = _strip_to_brackets(content or "", "[", "]")
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, list) else None
