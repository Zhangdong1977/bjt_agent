"""暗标检查「取消原因」的唯一定义处（2026-11-28 批次一 1.1）。

历史缺陷：三条语义完全不同的链路复用了同一个「取消」标志——

* 用户点「取消检查」；
* 用户关闭 Word 任务窗格 / 页面卸载（工具会话被关）；
* 插件因文档快照失效或活动文档切换，把**工具调用**判失败回传。

三者最后都落库成 ``status=cancelled`` + ``error_message="用户取消了暗标检查"``，
而且一律扣费。复盘窗口内 45 个「用户取消」全部不是用户点的（32 号复盘 §四）。

本模块只放**常量与纯函数**（不 import 模型/DB/Redis），供 API 层、Celery 任务层、
计费层三处引用，避免各处各写一份字面量。
"""

from __future__ import annotations

import re
from typing import Any, Mapping

# ---------------------------------------------------------------------------
# cancel_reason 枚举（落库值；迁移 052，blind_check_tasks.cancel_reason VARCHAR(32)）
# ---------------------------------------------------------------------------

USER = "user"
SESSION_CLOSED = "session_closed"
SNAPSHOT_STALE = "snapshot_stale"
DOCUMENT_SWITCHED = "document_switched"

CANCEL_REASONS: frozenset[str] = frozenset(
    {USER, SESSION_CLOSED, SNAPSHOT_STALE, DOCUMENT_SWITCHED}
)

# 原因的具体程度：数值大的更具体，只允许向更具体的方向改写（见 apply_cancel_reason）。
_REASON_PRIORITY: dict[str, int] = {
    SESSION_CLOSED: 1,
    SNAPSHOT_STALE: 2,
    DOCUMENT_SWITCHED: 2,
}

# 非用户原因中止：检查没跑完不是用户的选择，不计费。
WAIVED_CANCEL_REASONS: frozenset[str] = frozenset(
    {SESSION_CLOSED, SNAPSHOT_STALE, DOCUMENT_SWITCHED}
)


def is_waived_cancel_reason(value: Any) -> bool:
    """历史行没有 cancel_reason（NULL）——按「用户原因」处理，不计减免。"""
    return isinstance(value, str) and value in WAIVED_CANCEL_REASONS


# ---------------------------------------------------------------------------
# 面向用户的落库文案
# ---------------------------------------------------------------------------

# 用户主动取消：沿用原文案（前端、复盘脚本、巡检 SQL 都按它检索）。
USER_CANCELLED_MESSAGE = "用户取消了暗标检查"
# 页面关闭：沿用原文案（接口此前就写的是这句）。
SESSION_CLOSED_MESSAGE = "Word 页面已关闭，检查已取消"

SNAPSHOT_STALE_MESSAGE = "文档内容已变化，本次检查已中止，请重新发起检查"
DOCUMENT_SWITCHED_MESSAGE = "Word 文档已切换，本次检查已中止，请重新建立暗标检查任务"

CANCEL_MESSAGES: dict[str, str] = {
    USER: USER_CANCELLED_MESSAGE,
    SESSION_CLOSED: SESSION_CLOSED_MESSAGE,
    SNAPSHOT_STALE: SNAPSHOT_STALE_MESSAGE,
    DOCUMENT_SWITCHED: DOCUMENT_SWITCHED_MESSAGE,
}


# ---------------------------------------------------------------------------
# 插件回传的工具失败文案 → 取消原因
#
# 这两类失败不是「异常」而是插件对文档状态的正常判定，以 success=false 的
# **工具结果**回传。来源：sales/dev/easy-bid/easy-bid-plugin/platform/MyTaskPane.cs
# 的 ExecuteBlindTool（基线 4cfdb5e 时在 :1352-1361；插件侧 2026-11-28 起行号
# 漂移到 :1373 / :1380，文案未变）：
#   文档切换 →「Word 文档已切换，请重新建立暗标检查任务」
#   快照失效 →「Word 文档已修改，当前检查快照失效，请重新检查」
#
# 未升级的旧插件回传的仍是这两句原文，所以按**包含**匹配即可向后兼容。
# 同一个文件里另有两句带同样前缀但属于「标书生成写入定位」链路的文案
# （「请重新打开页面」「请重新定位插入点后重试」），暗标链路不会收到，且下表的
# 关键词更具体，不会被误命中。
# ---------------------------------------------------------------------------

# (cancel_reason, 匹配关键词)；顺序即匹配优先级。
_TOOL_FAILURE_CANCEL_MARKERS: tuple[tuple[str, str], ...] = (
    # 插件活动文档已不是发起检查时的那份
    (DOCUMENT_SWITCHED, "Word 文档已切换，请重新建立暗标检查任务"),
    # 插件当前快照与任务绑定的 snapshot_id 不一致
    (SNAPSHOT_STALE, "当前检查快照失效"),
)

# broker 侧对「成功结果但 snapshot_id 变了」的降级文案（vsto_tool_broker._finish_call
# 与 api/vsto_tools.submit_tool_result 共用同一句），语义等同快照失效。
_BROKER_SNAPSHOT_CHANGED_MARKER = "Word 文档快照已变化，本次工具结果已作废"

_DOCUMENT_SWITCHED_PATTERN = re.compile(re.escape(_TOOL_FAILURE_CANCEL_MARKERS[0][1]))
_SNAPSHOT_STALE_PATTERN = re.compile(
    "|".join(re.escape(token) for token in (_TOOL_FAILURE_CANCEL_MARKERS[1][1], _BROKER_SNAPSHOT_CHANGED_MARKER))
)


def cancel_reason_for_tool_error(error: Any) -> str | None:
    """工具失败文案若表示「文档状态已变」，返回对应 cancel_reason，否则 None。

    只识别上面两句话；超时、熔断、会话失效、未知工具等一律返回 None——
    它们不是取消，仍按原路径处理。
    """
    text = error if isinstance(error, str) else (str(error) if error else "")
    if not text:
        return None
    if _DOCUMENT_SWITCHED_PATTERN.search(text):
        return DOCUMENT_SWITCHED
    if _SNAPSHOT_STALE_PATTERN.search(text):
        return SNAPSHOT_STALE
    return None


def message_for_cancel_reason(reason: Any) -> str:
    """按取消原因给出面向用户的文案；未知/历史值回落到「用户取消」原文案。"""
    return CANCEL_MESSAGES.get(reason, USER_CANCELLED_MESSAGE) if isinstance(reason, str) else USER_CANCELLED_MESSAGE


def apply_cancel_reason(task: Any, reason: str) -> None:
    """把一次「非用户取消」落到任务对象上：已结束的任务不动，原因只向更具体的方向改。

    规则：
      * 任务已 completed / failed：不动。
      * 任务已是「用户取消」（cancel_reason == user）：**不动**。用户确实点了取消，
        这一次就照常计费；迟到的文档状态失败不能把它改成减免。
      * 其余只允许向更具体的方向改写：
        snapshot_stale / document_switched > session_closed。

    为什么需要优先级——快照失效这条链有两个写入方，时序不确定：
      1. 插件回传失败结果 → worker（轮询 0.5 s）抛异常 → 这里写 snapshot_stale；
      2. 同一个失败结果经前端转发后，前端自动刷新文档上下文并关闭旧会话
         → ``api/vsto_tools.close_session`` 写 session_closed。
    无论谁先到，最终都应是更具体的 snapshot_stale（两者都减免，但归因口径
    必须准确——「页面已关闭」会让复盘把快照问题算成用户关窗格）。

    注意本函数不提交事务；调用方负责 ``commit``。
    """
    if getattr(task, "status", None) in {"completed", "failed"}:
        return
    current = getattr(task, "cancel_reason", None)
    if current == USER:
        return
    if _REASON_PRIORITY.get(reason, 0) < _REASON_PRIORITY.get(current or "", 0):
        # 新原因更笼统（如已是快照失效，又来了页面关闭）：保留原值。
        return
    task.status = "cancelled"
    task.cancel_reason = reason
    task.error_message = message_for_cancel_reason(reason)


def cancelled_task_payload(task: Any) -> dict[str, Any]:
    """SSE ``status`` 事件与接口返回的取消载荷：带上 cancel_reason 供页面区分提示。"""
    payload: dict[str, Any] = {"status": "cancelled"}
    reason = getattr(task, "cancel_reason", None)
    if reason:
        payload["cancel_reason"] = reason
        payload["message"] = getattr(task, "error_message", None) or message_for_cancel_reason(reason)
    return payload


def waived_cancel_reason(task: Any) -> str | None:
    """任务若是「非用户原因取消」，返回该原因（供计费层判断减免），否则 None。

    只看 ``status == "cancelled"``：completed/failed 的任务即使带 cancel_reason
    （理论上不会出现）也不减免——看门狗把悬挂任务扫成 failed 时必须照常计费。
    """
    if getattr(task, "status", None) != "cancelled":
        return None
    reason = getattr(task, "cancel_reason", None)
    return reason if is_waived_cancel_reason(reason) else None


def is_document_state_cancel(result: Mapping[str, Any] | None) -> str | None:
    """broker 归一化结果 → 取消原因（非此类失败返回 None）。"""
    if not isinstance(result, Mapping) or result.get("success"):
        return None
    return cancel_reason_for_tool_error(result.get("error"))
