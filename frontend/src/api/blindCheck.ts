import type { AxiosProgressEvent } from "axios";
import apiClient, { getAccessToken } from "@/api/client";
import type { ItemLevel, LevelSource, SchemeStartRequest, SupportMode } from "@/api/blindCheckScheme";
import { getFileExtension, uploadDocumentWarning } from "@/utils/uploadValidation";

const API_BASE = (import.meta.env.VITE_API_BASE || "/api").replace(/\/$/, "");

export interface VstoToolSession {
  id: string;
  status: string;
  document_name: string | null;
  document_revision: string | null;
  snapshot_id: string | null;
  expires_at: string;
}

export interface BlindCheckScope {
  mode: "whole_document";
  confirmed: boolean;
}

/** 方案化暗标检查的计费方式（任务 35，49 号文档决定 8 / 9）。
 *  free：启用的检查项都不产生模型 / OCR 用量——发起不预检余额（零余额也能用），结算不落消费流水；
 *  paid：含要用模型的检查项，照旧预检余额、按用量结算。以服务端返回为准。 */
export type BlindCheckBillingMode = "free" | "paid";
export interface BlindCheckBilling {
  mode: BlindCheckBillingMode;
}

/** 目录里不产生模型 / OCR 用量的支持方式——与后端 services/blind_check_catalog.py 的 FREE_SUPPORT_MODES
 *  同值，改一边要一起改。页面只用它在点「开始检查」之前预判本次是否免费；发起后以响应的 billing 为准。 */
export const SCHEME_FREE_SUPPORT_MODES: readonly SupportMode[] = ["deterministic", "heuristic", "layout"];

export interface BlindCheckTask {
  id: string;
  // 仅旧流程有值；方案化流程（web / 插件新流程）没有工具会话，为 null
  tool_session_id: string | null;
  requirement_text: string;
  document_name: string | null;
  document_revision: string | null;
  snapshot_id: string | null;
  scope: BlindCheckScope | null;
  status: string;
  celery_task_id: string | null;
  summary: Record<string, unknown> | null;
  error_message: string | null;
  // user / session_closed / snapshot_stale / document_switched；历史行与未取消任务为 null
  cancel_reason?: string | null;
  // 任务来源：plugin_legacy=旧流程 / plugin=插件新流程 / web=web 端
  channel?: "plugin_legacy" | "plugin" | "web";
  scheme_id?: string | null;
  scheme_name?: string | null;
  document_id?: string | null;
  annotated_generated_at?: string | null;
  // 方案化流程的计费方式（任务 35）；旧流程的任务与任务 35 之前发起的行为 null
  billing?: BlindCheckBilling | null;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
}

export interface BlindCheckEvidence {
  text: string;
  page_number: number | null;
  paragraph_index: number | null;
  story: string | null;
  locateable: boolean;
}

export interface BlindCheckFinding {
  id: string;
  task_id: string;
  category: string;
  severity: string;
  verdict: string;
  title: string;
  description: string;
  evidence_text: string | null;
  page_number: number | null;
  paragraph_index: number | null;
  location: Record<string, unknown> | null;
  rule_reference: string | null;
  evidences: BlindCheckEvidence[] | null;
  rule_references: string[] | null;
  confidence: number | null;
}

export interface BlindCheckResults {
  task_id: string;
  status: string;
  summary: Record<string, unknown> | null;
  findings: BlindCheckFinding[];
}

export interface ToolResultPayload {
  tool_session_id: string;
  call_id: string;
  success: boolean;
  data?: Record<string, unknown>;
  content?: string;
  error?: string | null;
  snapshot_id?: string | null;
}

export interface ToolProgressPayload {
  tool_session_id: string;
  call_id: string;
  checked_count?: number | null;
  cursor?: number | null;
  total?: number | null;
}

export async function createVstoToolSession(payload: Record<string, unknown> = {}) {
  const response = await apiClient.post<VstoToolSession>("/vsto-tools/sessions", payload);
  return response.data;
}

export async function heartbeatVstoToolSession(sessionId: string) {
  const response = await apiClient.post<VstoToolSession>(`/vsto-tools/sessions/${encodeURIComponent(sessionId)}/heartbeat`);
  return response.data;
}

export async function closeVstoToolSession(sessionId: string) {
  await apiClient.post(`/vsto-tools/sessions/${encodeURIComponent(sessionId)}/close`);
}

export async function createBlindCheckTask(payload: {
  tool_session_id: string;
  requirement_text: string;
  document_name?: string | null;
  document_key?: string | null;
  document_revision?: string | null;
  scope?: BlindCheckScope;
}) {
  const response = await apiClient.post<BlindCheckTask>("/blind-check/tasks", payload);
  return response.data;
}

// ============================================================
// 方案化流程（任务 06）：上传待检文档 + 发起检查。数据约定见 api/blindCheckScheme.ts
// ============================================================

/** 暗标检查的待检文档（POST /documents/blind-check 的返回）。
 *  只落盘、不解析，没有解析产物；上传成功后 status 恒为 ready。 */
export interface BlindCheckDocument {
  id: string;
  original_filename: string;
  status: string;
  created_at: string;
}

/** 选文件阶段的本地校验（与后端同一口径）：本期只收 docx；大小、文件名沿用审查上传的校验。 */
export function blindCheckUploadWarning(file: File): string | null {
  const ext = getFileExtension(file.name);
  if (ext === "doc") {
    return `「${file.name}」是 .doc（Word 97-2003）旧版格式，本期只支持 .docx。请用 Word「另存为 .docx」后重新上传。`;
  }
  if (ext !== "docx") {
    return `暂不支持 ${ext || "未知"} 格式，请上传 .docx 文件`;
  }
  return uploadDocumentWarning(file);
}

/** 上传暗标检查的待检文档（multipart，本期只收 docx）。
 *  错误：400 扩展名 / 文件头 / 文件名不符、413 超过大小上限，detail 是可直接展示的文案。 */
export async function uploadBlindCheckDocument(
  file: File,
  onUploadProgress?: (event: AxiosProgressEvent) => void,
): Promise<BlindCheckDocument> {
  const warning = blindCheckUploadWarning(file);
  if (warning) throw new Error(warning);

  const formData = new FormData();
  formData.append("file", file);
  const response = await apiClient.post<BlindCheckDocument>("/documents/blind-check", formData, {
    // 必须显式给 multipart：apiClient 实例默认的 Content-Type 是 application/json，
    // axios 1.x 遇到「JSON 头 + FormData」会把表单转成 JSON（文件丢失）。这里不带 boundary，由浏览器补。
    headers: { "Content-Type": "multipart/form-data" },
    onUploadProgress,
  });
  return response.data;
}

/** 插件导出上传用的绝对地址（任务 22）：路径与 uploadBlindCheckDocument 相同
 *  （POST /documents/blind-check）。插件按「scheme + host + port 与页面同源」校验后才上传，
 *  所以必须给绝对地址——VITE_API_BASE 是相对路径时取 window.location.origin。 */
export function blindCheckDocumentUploadUrl(): string {
  return new URL(`${API_BASE}/documents/blind-check`, window.location.origin).toString();
}

/** 方案化流程发起检查：检查项只提交 raw，服务端按检测项目录重新规范化后落方案快照。
 *  错误：404 文档不存在或不是当前用户的；422 文档不是暗标上传件 / 没有启用的检查项 / 某项规范化失败
 *  （文案指出第几项）；409 同一文档已有进行中的检查，或账号已有未结算的 AI 任务；402 余额不足。 */
export async function startSchemeBlindCheckTask(payload: SchemeStartRequest): Promise<BlindCheckTask> {
  const response = await apiClient.post<BlindCheckTask>("/blind-check/scheme/tasks", payload);
  return response.data;
}

export async function getBlindCheckTask(taskId: string) {
  const response = await apiClient.get<BlindCheckTask>(`/blind-check/tasks/${encodeURIComponent(taskId)}`);
  return response.data;
}

export async function getBlindCheckResults(taskId: string) {
  const response = await apiClient.get<BlindCheckResults>(`/blind-check/tasks/${encodeURIComponent(taskId)}/results`);
  return response.data;
}

export async function cancelBlindCheckTask(taskId: string) {
  const response = await apiClient.post<BlindCheckTask>(`/blind-check/tasks/${encodeURIComponent(taskId)}/cancel`);
  return response.data;
}

// ============================================================
// 方案化流程的报告（任务 07）：逐项结果 + 违规记录。口径见后端 services/blind_check_engine
// ============================================================

/** 逐项结果的状态。「不适用」（文档里没有这类对象）与「需人工确认」都不算通过。 */
export type BlindCheckItemStatus =
  | "passed"
  | "failed"
  | "needs_confirmation"
  | "not_supported"
  | "not_applicable"
  | "skipped";

/** 一处违规记录：要求值见所属逐项结果，这里给实际值、位置、原文摘录、等级。 */
export interface BlindCheckViolation {
  id: string;
  item_result_id: string;
  group_key: string;
  item_key: string;
  level: ItemLevel;
  // 正文段序号（1 起，含表格内段落）；页眉页脚、节级记录为 null
  paragraph_index: number | null;
  // 违规文字在段落文本里的半开区间（按码点计）；段级 / 节级记录为 null
  char_start: number | null;
  char_end: number | null;
  // main=正文 / header-N=页眉 / footer-N=页脚 / textbox-N=文本框
  story: string;
  // 所属节序号，0 起；不在节里为 null
  section_index: number | null;
  location_label: string;
  excerpt: string | null;
  actual_value: unknown;
  actual_display: string;
  detail: string;
}

/** 一个检查项的结论；报告里带出的 violations 只是前 N 条，其余用 getBlindCheckViolations 分页取。 */
export interface BlindCheckItemResult {
  id: string;
  task_id: string;
  group_key: string;
  item_key: string;
  group_label: string;
  label: string;
  raw: string | null;
  expected_value: unknown;
  expected_display: string;
  level: ItemLevel;
  level_source: LevelSource;
  enabled: boolean;
  status: BlindCheckItemStatus;
  // 违规真实总数（不受每项 5000 条存储上限影响）
  violation_count: number;
  actual_summary: string | null;
  coverage_note: string | null;
  // 违规记录是否只存了前一部分
  truncated: boolean;
  sort_order: number;
  violations: BlindCheckViolation[];
}

export interface BlindCheckReportGroup {
  group_key: string;
  group_label: string;
  item_count: number;
  violation_count: number;
  by_status: Record<BlindCheckItemStatus, number>;
  items: BlindCheckItemResult[];
}

/** 计数：与任务 summary 同口径。 */
export interface BlindCheckReportSummary {
  total_violations: number;
  by_level: Record<ItemLevel, number>;
  by_status: Record<BlindCheckItemStatus, number>;
}

/** 方案化流程的检查报告。8 个分组按目录顺序都给（没有检查项的是空壳）；
 *  旧流程任务与还没跑完的任务分组为空、计数为 0。 */
export interface BlindCheckReport {
  task_id: string;
  status: string;
  summary: BlindCheckReportSummary;
  groups: BlindCheckReportGroup[];
}

export interface BlindCheckViolationPage {
  total: number;
  offset: number;
  limit: number;
  items: BlindCheckViolation[];
}

export interface BlindCheckViolationQuery {
  group_key?: string;
  item_key?: string;
  level?: ItemLevel;
  offset?: number;
  limit?: number;
}

export const BLIND_CHECK_REPORT_LIMIT_MAX = 100;
export const BLIND_CHECK_VIOLATION_PAGE_LIMIT_MAX = 500;

/** 方案化流程的检查报告：按分组给逐项结果，每项带前 limit 条违规记录（默认 10，最多 100）。
 *  404 任务不存在或不是当前用户的。 */
export async function getBlindCheckReport(taskId: string, limit?: number): Promise<BlindCheckReport> {
  const response = await apiClient.get<BlindCheckReport>(
    `/blind-check/tasks/${encodeURIComponent(taskId)}/report`,
    { params: limit === undefined ? undefined : { limit } },
  );
  return response.data;
}

/** 分页加载违规记录：按检测项（group_key + item_key）或等级筛，按文档位置排；limit 默认 50、最多 500。
 *  level 只收 fatal / normal / info，其余 422。 */
export async function getBlindCheckViolations(
  taskId: string,
  query: BlindCheckViolationQuery = {},
): Promise<BlindCheckViolationPage> {
  const response = await apiClient.get<BlindCheckViolationPage>(
    `/blind-check/tasks/${encodeURIComponent(taskId)}/violations`,
    { params: query },
  );
  return response.data;
}

// ============================================================
// 历史列表（任务 21）：当前用户的暗标检查任务，分页。口径见后端 api/blind_check.py 的 list_tasks
// ============================================================

/** 任务来源：plugin_legacy=旧流程（Word 插件里粘贴要求）/ plugin=插件新流程 / web=web 端 */
export type BlindCheckChannel = "plugin_legacy" | "plugin" | "web";

/** 历史列表里的一条暗标检查任务（GET /blind-check/tasks 的 items 元素）。
 *  violation_total 是问题数量，口径与报告页一致（各检测项 violation_count 之和）；
 *  null = 还没有逐项结果：旧流程任务，或方案化任务还没跑完 / 失败 / 取消。 */
export interface BlindCheckTaskListItem {
  id: string;
  document_name: string | null;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  // 方案名称；旧流程任务没有方案，为 null（页面显示占位）
  scheme_name: string | null;
  channel: BlindCheckChannel;
  status: string;
  violation_total: number | null;
  // 检查完成且问题数量大于 0：可以下载批注文档（与报告页「下载批注文档」按钮可点是同一个判据）
  has_annotated: boolean;
}

export interface BlindCheckTaskList {
  // 当前用户的任务总数（不受分页影响）
  total: number;
  offset: number;
  limit: number;
  items: BlindCheckTaskListItem[];
}

/** 列表接口每页条数的上限 */
export const BLIND_CHECK_TASK_LIST_LIMIT_MAX = 100;

/** 当前用户的暗标检查任务，按创建时间倒序分页。limit 默认 20、最多 100；offset 超过总数时 items 为空、total 照给。 */
export async function listBlindCheckTasks(offset = 0, limit = 20): Promise<BlindCheckTaskList> {
  const response = await apiClient.get<BlindCheckTaskList>("/blind-check/tasks", { params: { offset, limit } });
  return response.data;
}

/** 取出当前用户的全部暗标检查任务。「历史标书」页把它与项目列表合并后在前端分页，所以要全量：
 *  每批取 BLIND_CHECK_TASK_LIST_LIMIT_MAX 条，取到 total 为止；某一页意外地返回空就停，不空转。 */
export async function listAllBlindCheckTasks(): Promise<BlindCheckTaskListItem[]> {
  const all: BlindCheckTaskListItem[] = [];
  for (;;) {
    const page = await listBlindCheckTasks(all.length, BLIND_CHECK_TASK_LIST_LIMIT_MAX);
    all.push(...page.items);
    if (page.items.length === 0 || all.length >= page.total) return all;
  }
}

export async function submitVstoToolResult(payload: ToolResultPayload) {
  await apiClient.post("/vsto-tools/results", payload);
}

/** VSTO 扫描进度心跳（ADR-0003）：只带计数，让后端把等待期限往后推。 */
export async function submitVstoToolProgress(payload: ToolProgressPayload) {
  await apiClient.post("/vsto-tools/progress", payload);
}

export function blindCheckStreamUrl(taskId: string) {
  return `${API_BASE}/blind-check/tasks/${encodeURIComponent(taskId)}/stream`;
}

export function blindCheckToken() {
  return getAccessToken();
}
