/**
 * 暗标检查报告的展示口径（任务 08）：状态的中文与颜色、时间格式、要求值与实际值怎么取。
 * 只放纯函数与常量，给 components/blind-check/BlindCheckReport*.vue 共用。
 * 检查项不分等级（2026-12-23 起，一律按废标项计）：报告不再显示等级标签与按等级的计数，
 * 接口里的 level / by_level 字段还在，页面不读。
 */

import type { BlindCheckItemResult, BlindCheckItemStatus, BlindCheckTask, BlindCheckViolation } from "@/api/blindCheck";

/** 每个检测项默认展开的记录条数（报告接口默认每项带 10 条）；「加载全部」按页取余下的 */
export const DEFAULT_RECORD_LIMIT = 10;
/** 「加载全部」每页条数（接口上限 500） */
export const LOAD_ALL_PAGE_SIZE = 200;

export const ITEM_STATUS_LABELS: Record<BlindCheckItemStatus, string> = {
  passed: "通过",
  failed: "不通过",
  needs_confirmation: "需人工确认",
  not_supported: "暂不支持",
  not_applicable: "不适用",
  skipped: "未设置或已停用",
};

export const ITEM_STATUS_TAG_COLORS: Record<BlindCheckItemStatus, string> = {
  passed: "green",
  failed: "red",
  needs_confirmation: "gold",
  not_supported: "default",
  not_applicable: "default",
  skipped: "default",
};

/** 检查项的状态 → 报告里归哪个区 */
export type ReportSection = "failed" | "needs_confirmation" | "unchecked" | "passed";

export function sectionOf(status: BlindCheckItemStatus): ReportSection {
  if (status === "failed") return "failed";
  if (status === "needs_confirmation") return "needs_confirmation";
  if (status === "passed") return "passed";
  // 暂不支持 / 不适用 / 未设置或已停用：都没有自动检查出结论，折在一个区里
  return "unchecked";
}

const TASK_STATUS_LABELS: Record<string, string> = {
  created: "排队中",
  waiting_for_document: "等待文档",
  running: "检查中",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

export function taskStatusLabel(status: string | null | undefined): string {
  return (status && TASK_STATUS_LABELS[status]) || status || "—";
}

/** 时间的展示：接口给的是 ISO 串，按本地时区显示到分钟 */
export function formatReportTime(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString("zh-CN", { hour12: false, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}

/** 检查时间：完成时间优先，其次开始时间，再其次是创建时间 */
export function reportTimeOf(task: BlindCheckTask | null): string {
  return formatReportTime(task?.completed_at || task?.started_at || task?.created_at);
}

const TASK_STATUS_COLORS: Record<string, string> = {
  created: "default",
  waiting_for_document: "default",
  running: "processing",
  completed: "success",
  failed: "error",
  cancelled: "warning",
};

export function taskStatusColor(status: string | null | undefined): string {
  return (status && TASK_STATUS_COLORS[status]) || "default";
}

/** 要求值：展示串优先，缺时用要求原文；都没有时按「未设置」 */
export function expectedText(item: Pick<BlindCheckItemResult, "expected_display" | "raw">): string {
  return item.expected_display || item.raw || "未设置";
}

/** 实际值：记录自己的展示串优先，缺时用检查项的实际值概况 */
export function actualText(
  violation: Pick<BlindCheckViolation, "actual_display">,
  item: Pick<BlindCheckItemResult, "actual_summary">,
): string {
  return violation.actual_display || item.actual_summary || "—";
}
