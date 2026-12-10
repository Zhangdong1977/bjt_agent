import { getAccessToken } from "@/api/client";
import { validationErrorText } from "@/utils/apiError";

const API_BASE = (import.meta.env.VITE_API_BASE || "/api").replace(/\/$/, "");

/** AI编标（bid-wizard）四阶段向导 API（doc/workspace/20-bid-wizard.md §5.2）。 */

export type WizardStage = "material" | "requirement" | "outline" | "writing";

export interface WizardSpecChart {
  // 与后端 SpecChartPlan.type / bidfig 原语全集一致（mermaid 仅存量展示）
  type: "table" | "mermaid" | "pie" | "bar" | "arch" | "flow" | "seq" | "gantt";
  title: string;
  points?: string | null;
}

export interface WizardSpecNode {
  node_id: string;
  title: string;
  level: number;
  summary?: string | null;
  article_count?: number;
  text_count?: number;
  charts?: WizardSpecChart[] | null;
}

export interface WizardQuestion {
  id: string;
  topic: string;
  question: string;
  why?: string;
  suggested_answer?: string;
  source?: string;
  inferred?: boolean;
  action?: "answered" | "adopted" | "skipped" | "supplemented" | null;
  answer?: string | null;
  effective_answer?: string | null;
  round?: number | null; // ≥2 为追问轮（首轮无此字段视为 1）
}

export type GenerationPart = "business" | "technical";

/** 生成要求（决策 38-41）：编写需求里固定的三项硬约束子结构；word_count 为空=草稿，进大纲时必填。
 * 2026-10-23：parts 固定技术（商务屏蔽）；2026-10-24：fig_mode 固定 bidfig（废弃 mermaid，
 * 类型保留 "mermaid" 仅为承接存量向导数据展示）。 */
export interface GenerationOptions {
  parts: GenerationPart[];
  word_count: number | null;
  charts: boolean;
  fig_mode?: "mermaid" | "bidfig";
  /** 目录层数（2026-11-19）：大纲最大层级，2-6，默认 4；旧数据缺省=4。 */
  outline_depth?: number;
}

export const GENERATION_WORD_COUNT_MIN = 1_000;
/** 2026-12-09 自 100 万放到 500 万（与章节上限 500 一起放开）；超出按目录层数估算的可写篇幅时只提示、不拦截。 */
export const GENERATION_WORD_COUNT_MAX = 5_000_000;
/** 目录层数可选项（2026-11-19）：2-6 级，默认 4（与历史 1-4 级行为一致）。 */
export const GENERATION_OUTLINE_DEPTH_CHOICES = [2, 3, 4, 5, 6] as const;
export const OUTLINE_DEPTH_DEFAULT = 4;
/** 大纲章节总数上限（含子章节），与后端 OUTLINE_MAX_NODES 一致（2026-11-25 生产工单：
 * 满额大纲再加章节只会得到「请求失败（422）」；同日上限自 60 调到 120；2026-12-09 自 120 调到 500：
 * 生成与审读的章节数上限扩到 500）。AI 生成/修改超出时
 * 后端按优先级取舍（保评分项章节、新增的先让位）并在 spec_notice 里说明；手工保存超出则 422。 */
export const OUTLINE_MAX_NODES = 500;
/** AI 生成大纲的章节总数上限（含后端分段扩写补上的章节，与后端 SPEC_PLAN_MAX_NODES 一致）。单次模型调用
 * 能生成的章数另由后端按字数要求计算（60～200 章，50 万字及以下仍是 60）：首轮按它生成，可写篇幅不够时
 * 后端再把小节分批细分，总数不超过这里。与系统上限 OUTLINE_MAX_NODES 是两回事：系统上限管手工加章节最多能到多少。 */
export const SPEC_PLAN_MAX_NODES = 500;
/** 篇幅口径（2026-12-09 生产复盘：要求 50 万字的任务只写出 62%，大纲规划的 56 万里有 12 万是父章节的
 * 预算，而父章节实际只写一段导语）。含子章节的父章节按导语上限计（最多 2 段 × 每段 400 字），正文小节
 * 按「段落数 × 每段字数」计。与后端 chapter_intro_budget / writable_plan_words 是同一规则，改一侧必须同步。 */
export const INTRO_ARTICLE_MAX = 2;
export const INTRO_TEXT_MAX = 400;
/** 对账时单个正文小节的预算上限（与后端 LEAF_BUDGET_MAX 一致）：预算更高的章节要靠撰写阶段的
 * 自动续写才能写足，16,000 字是实测续写一轮能稳定补到的量。 */
export const LEAF_BUDGET_MAX = 16_000;
/** 各目录层数下正文小节占大纲节点数的比例（2026-11 起生产 30 份大纲实测）。 */
const LEAF_SHARE_BY_DEPTH: Record<number, number> = { 2: 0.8, 3: 0.65, 4: 0.6, 5: 0.58, 6: 0.55 };

/** 单章规划篇幅 = 段落数 × 每段字数（缺省值与后端 node_budget_words 一致：段数缺省 2、每段字数缺省 400）。 */
export function plannedWords(node: WizardSpecNode): number {
  return Math.max(1, node.article_count || 2) * Math.max(1, node.text_count || 400);
}

/** 含子章节的父章节只写章首导语，篇幅按导语上限计（后端 chapter_intro_budget 同口径）。 */
export function introPlanWords(node: WizardSpecNode): number {
  return (
    Math.min(Math.max(1, node.article_count || 2), INTRO_ARTICLE_MAX) *
    Math.min(Math.max(1, node.text_count || 400), INTRO_TEXT_MAX)
  );
}

/** 大纲的可写篇幅：正文小节按规划篇幅计，父章节按导语上限计（后端 writable_plan_words 同口径）。
 * 大纲按目录顺序排列，紧随其后的节点层级更深即为父章节——按结构判定，编辑中尚未保存时同样准确。 */
export function writablePlanWords(nodes: WizardSpecNode[]): number {
  return nodes.reduce((sum, node, index) => {
    const isParent = (nodes[index + 1]?.level ?? 0) > node.level;
    return sum + (isParent ? introPlanWords(node) : plannedWords(node));
  }, 0);
}

/** 按目录层数估算一次生成最多能写出的字数（后端 max_writable_words 同口径）：规划章数上限 × 正文小节占比
 * × 单节预算上限。只用于填写字数要求时的事前提示。 */
export function maxWritableWords(depth: number): number {
  const share = LEAF_SHARE_BY_DEPTH[depth] ?? 0.6;
  return Math.round(SPEC_PLAN_MAX_NODES * share * LEAF_BUDGET_MAX);
}
/** 章节各字段的可编辑范围，与后端 SpecNode 约束一致（越界的值后端会拒）。 */
export const SPEC_TITLE_MAX_CHARS = 200;
export const SPEC_SUMMARY_MAX_CHARS = 2_000;
export const SPEC_LEVEL_MAX = 6;
export const SPEC_ARTICLE_COUNT_MIN = 1;
export const SPEC_ARTICLE_COUNT_MAX = 8;
export const SPEC_TEXT_COUNT_MIN = 100;
export const SPEC_TEXT_COUNT_MAX = 3_000;
export const SPEC_CHARTS_MAX = 6;
/** 字数快捷档（决策 40）：5万/10万/20万/30万/50万/80万/100万；2026-12-09 字数上限放到 500 万后追加 200万/300万/500万 */
export const GENERATION_WORD_COUNT_PRESETS = [
  50_000, 100_000, 200_000, 300_000, 500_000, 800_000, 1_000_000, 2_000_000, 3_000_000, 5_000_000,
];

/** 「额外的需求」问答历史条目（决策 43）。 */
export interface WizardQaHistoryItem {
  question: string;
  answer: string;
  created_at?: string | null;
  adopted?: boolean;
}

/** 应答口径三态（23 号 O3）：existing=现有已实现/build=本项目建设/confirm=待确认。 */
export type CapabilityStance = "existing" | "build" | "confirm";

/** 口径建议置信度（2026-11-19 口径确认项）：AI 对自己建议口径的把握。 */
export type CapabilityConfidence = "high" | "medium" | "low";

export interface WizardCapabilityItem {
  title: string;
  requirement?: string;
  stance: CapabilityStance;
  evidence?: string;
  /** 决策包（口径确认项）：置信度 + 要确认什么/找谁/补什么证据/错判风险。 */
  confidence?: CapabilityConfidence;
  confirm_question?: string;
  confirm_owner?: string;
  evidence_needed?: string;
  risk_note?: string;
  note?: string;
  confirmed?: boolean;
}

/** 口径卡（23 号 O4）：统一称谓/公司名/项目名/禁词——注入全部下游 prompt、驱动机检。 */
export interface WizardStyleCard {
  company_name?: string;
  project_short_name?: string;
  self_reference: "我司" | "我公司" | "我方" | "本公司";
  forbidden_words?: string[];
  notes?: string;
}

export interface Wizard {
  id: string;
  project_id: string;
  stage: WizardStage;
  status: string;
  analysis?: Record<string, unknown> | null;
  questionnaire?: {
    questions?: WizardQuestion[];
    followup?: { auto_rounds?: number; status?: "active" | "done" } | null;
  } | null;
  requirements?: {
    questions?: WizardQuestion[];
    generation_options?: GenerationOptions | null;
    capability_map?: WizardCapabilityItem[] | null;
    style_card?: WizardStyleCard | null;
  } | null;
  spec?: WizardSpecNode[] | null;
  spec_previous?: WizardSpecNode[] | null;
  spec_confirmed_at?: string | null;
  /** 仅生成/AI 修改的响应携带：大纲超上限被取舍时说明去掉了哪些章节（不落库）。 */
  spec_notice?: string | null;
  requirements_stale: boolean;
  spec_stale: boolean;
  error_message?: string | null;
  qa_history?: WizardQaHistoryItem[] | null;
  created_at: string;
  updated_at: string;
}

export interface WizardMaterial {
  id: string;
  document_id: string;
  category?: string | null;
  index_status: "pending" | "indexing" | "indexed" | "failed";
  indexed_at?: string | null;
  index_error?: string | null;
  chunk_count?: number | null;
  original_filename?: string | null;
  doc_status?: string | null;
  word_count?: number | null;
  page_count?: number | null;
  created_at: string;
}

export interface WizardWritingTask {
  id: string;
  wizard_id: string;
  project_id: string;
  status: string;
  selected_nodes?: string[] | null;
  summary?: Record<string, unknown> | null;
  continue_of?: string | null;
  error_message?: string | null;
  started_at?: string | null;
  completed_at?: string | null;
  created_at: string;
}

/** 撰写完成期全稿机检条目（23 号 O1/O6，summary.doc_checks）。 */
export interface WizardDocCheck {
  severity: "error" | "warning" | string;
  node_id: string;
  type: string;
  detail: string;
}

/** 得分点覆盖矩阵行（23 号 O2，summary.score_coverage；is_business=批次五 E3 商务口径）。 */
export interface WizardScoreCoverage {
  title: string;
  weight?: string | null;
  criteria?: string | null;
  is_business?: boolean;
  /** 得分依据是投标人既有事实（持证人数/行驶证/过往经验等）：技术标正文只能写「（请补充）」，
   *  covered_by 恒空、不计入「未覆盖」——标「需商务附件支撑」（33 号 §5.2；旧任务无该字段）。 */
  needs_bidder_facts?: boolean;
  covered_by: string[];
}

/** 全稿图表统计（23 号批次五 E1，summary.fig_stats）；旧任务无该字段。 */
export interface WizardFigStats {
  fig_mode: string;
  mermaid: number;
  bidfig: number;
  degraded: number;
}

export interface WizardSection {
  node_id: string;
  title: string;
  summary?: string | null;
  chart_plan?: WizardSpecChart[] | null;
  status: "pending" | "generating" | "generated" | "written" | "failed";
  word_count?: number | null;
  written_at?: string | null;
  attempts: number;
  error_message?: string | null;
  /** 章节行所属任务（审读任务上下文展示跨任务底座时，底座章指向其源撰写任务——
   * 取内容/标记 written 必须用行级 task_id，不能用当前任务 id）。 */
  task_id?: string | null;
}

export interface WizardSectionContent {
  node_id: string;
  title: string;
  status: string;
  content: string | null;
  word_count: number | null;
}

/** 后端错误体 → 给用户看的文案：字符串 detail / 对象的 message / 校验错误数组，都没有才兜底。
 *  422 的校验错误是数组，不格式化的话用户只会看到「请求失败（422）」（2026-11-25 生产工单）。 */
function errorText(detail: unknown, status: number): string {
  if (typeof detail === "string" && detail.trim()) return detail;
  if (detail && typeof detail === "object" && "message" in detail) {
    const message = String((detail as { message?: unknown }).message || "").trim();
    if (message) return message;
  }
  return validationErrorText(detail) || `请求失败（${status}）`;
}

async function request<T>(
  method: "get" | "post" | "put" | "delete",
  path: string,
  body?: unknown,
): Promise<T> {
  const token = getAccessToken();
  const response = await fetch(`${API_BASE}${path}`, {
    method,
    headers: {
      ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) {
    let detail: unknown = null;
    try {
      detail = (await response.json())?.detail;
    } catch {
      /* ignore body parse errors */
    }
    const error = new Error(errorText(detail, response.status)) as Error & {
      status?: number;
      detail?: unknown;
    };
    error.status = response.status;
    error.detail = detail;
    throw error;
  }
  return (await response.json()) as T;
}

export async function getWizardAccess() {
  return request<{ enabled: boolean; mode: string }>("get", "/bid-wizard/access");
}

export async function estimateIndexCost(bytes: number) {
  return request<{ chars: number; estimated_tokens: number; estimated_points: number | null }>(
    "get",
    `/bid-wizard/estimate?bytes_size=${encodeURIComponent(bytes)}`,
  );
}

export async function createWizard(payload: { project_id?: string; project_name?: string } = {}) {
  return request<Wizard>("post", "/bid-wizard/wizards", payload);
}

export async function getActiveWizard() {
  return request<Wizard>("get", "/bid-wizard/wizards/active");
}

export async function getWizard(wizardId: string) {
  return request<Wizard>("get", `/bid-wizard/wizards/${encodeURIComponent(wizardId)}`);
}

export async function updateWizardStage(wizardId: string, stage: WizardStage) {
  return request<Wizard>("post", `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/stage`, {
    stage,
  });
}

/** 归档当前向导（数据保留，不再被 /wizards/active 恢复）——项目列表页「归档」动作。 */
export async function archiveWizard(wizardId: string) {
  return request<Wizard>("post", `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/archive`);
}

/** 恢复归档：status 回 active、回归档前 stage 断点（决策 28，可逆动作）。 */
export async function restoreWizard(wizardId: string) {
  return request<Wizard>("post", `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/restore`);
}

/** 删除项目（决策 29）：仅已归档可删；软删 project + 异步清理 workspace；计费流水不动。 */
export async function deleteWizard(wizardId: string) {
  return request<Wizard>("delete", `/bid-wizard/wizards/${encodeURIComponent(wizardId)}`);
}

export interface WizardListItem {
  wizard_id: string;
  project_id: string;
  project_name: string;
  stage: string;
  status: string;
  tender_filename: string | null;
  latest_writing_task: { id: string; status: string } | null;
  updated_at: string;
  created_at: string;
}

/** 项目列表页聚合（§4.0）：进行中 + 已归档两组，updated_at 倒序。 */
export async function listWizards() {
  return request<{ active: WizardListItem[]; archived: WizardListItem[] }>(
    "get",
    "/bid-wizard/wizards",
  );
}

/** multipart 上传（招标文件/素材共用；走 XHR 以便带上进度回调）。 */
function uploadFile(
  path: string,
  file: File,
  extraQuery: Record<string, string> = {},
  onProgress?: (percent: number) => void,
): Promise<WizardMaterial | Wizard> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const formData = new FormData();
    formData.append("file", file);
    const query = new URLSearchParams(extraQuery).toString();
    xhr.open("POST", `${API_BASE}${path}${query ? `?${query}` : ""}`);
    const token = getAccessToken();
    if (token) xhr.setRequestHeader("Authorization", `Bearer ${token}`);
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable && onProgress) {
        onProgress(Math.round((event.loaded / event.total) * 100));
      }
    };
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        try {
          resolve(JSON.parse(xhr.responseText));
        } catch (error) {
          reject(error);
        }
      } else {
        let detail = "";
        try {
          const parsed = JSON.parse(xhr.responseText)?.detail;
          detail = typeof parsed === "string" ? parsed : parsed?.message || `上传失败（${xhr.status}）`;
        } catch {
          detail = `上传失败（${xhr.status}）`;
        }
        const error = new Error(detail) as Error & { status?: number };
        error.status = xhr.status;
        reject(error);
      }
    };
    xhr.onerror = () => reject(new Error("网络错误，上传失败"));
    xhr.send(formData);
  });
}

export function uploadTender(wizardId: string, file: File, onProgress?: (p: number) => void) {
  return uploadFile(`/bid-wizard/wizards/${encodeURIComponent(wizardId)}/tender`, file, {}, onProgress);
}

export function uploadMaterial(
  wizardId: string,
  file: File,
  category: string | null,
  onProgress?: (p: number) => void,
) {
  return uploadFile(
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/materials`,
    file,
    category ? { category } : {},
    onProgress,
  );
}

export async function deleteTender(wizardId: string) {
  return request<Wizard>("delete", `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/tender`);
}

/** 删除一份招标文件（多文件口径：正文 + 补遗/澄清可并存，逐份删除）。 */
export async function deleteTenderDocument(wizardId: string, documentId: string) {
  return request<Wizard>(
    "delete",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/tender/${encodeURIComponent(documentId)}`,
  );
}

/** AI 解读招标文件（同步微任务）：招标要素 + suggested_materials 建议补素材。 */
export async function analyzeTenderDocument(wizardId: string) {
  return request<Wizard>(
    "post",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/analysis`,
  );
}

export async function listMaterials(wizardId: string) {
  return request<WizardMaterial[]>(
    "get",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/materials`,
  );
}

export async function deleteMaterial(wizardId: string, documentId: string) {
  return request<Wizard>(
    "delete",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/materials/${encodeURIComponent(documentId)}`,
  );
}

export async function getMaterialIndex(wizardId: string, documentId: string) {
  return request<{
    material_id: string;
    index_status: string;
    chunk_count: number | null;
    index_content: string | null;
  }>(
    "get",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/materials/${encodeURIComponent(documentId)}/index`,
  );
}

export async function reindexMaterial(wizardId: string, documentId: string) {
  return request<WizardMaterial>(
    "post",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/materials/${encodeURIComponent(documentId)}/reindex`,
  );
}

/** 开始检查：生成第一轮问卷。带生成要求时按生成内容限定检查范围（未含商务则不检查商务材料）。 */
export async function generateQuestionnaire(
  wizardId: string,
  generationOptions?: GenerationOptions | null,
) {
  const body: Record<string, unknown> = {};
  if (generationOptions) body.generation_options = generationOptions;
  return request<Wizard>(
    "post",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/questionnaire`,
    body,
  );
}

/** 再次检查（反馈⑭）：保留现有问答，基于最新素材索引追加一轮 grill-me 追问。 */
export async function generateQuestionnaireRound(
  wizardId: string,
  trigger: "manual" | "auto" = "manual",
) {
  return request<Wizard>(
    "post",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/questionnaire/round?trigger=${trigger}`,
  );
}

export async function saveRequirements(
  wizardId: string,
  answers: { question_id: string; action: "answered" | "adopted" | "skipped" | "supplemented"; answer?: string | null }[],
  generationOptions?: GenerationOptions | null,
) {
  // 不带 generation_options 时后端沿用已保存值；带则整体覆盖（决策 38）
  const body: Record<string, unknown> = { answers };
  if (generationOptions) body.generation_options = generationOptions;
  return request<Wizard>(
    "put",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/requirements`,
    body,
  );
}

export async function generateSpec(wizardId: string, outlineDepth?: number) {
  return request<Wizard>(
    "post",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/spec`,
    outlineDepth != null ? { outline_depth: outlineDepth } : undefined,
  );
}

export async function saveSpec(wizardId: string, spec: WizardSpecNode[]) {
  return request<Wizard>("put", `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/spec`, {
    spec,
  });
}

export async function reviseSpec(wizardId: string, instruction: string) {
  return request<Wizard>(
    "post",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/spec/revise`,
    { instruction },
  );
}

export async function rollbackSpec(wizardId: string) {
  return request<Wizard>("post", `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/spec/rollback`);
}

export async function confirmSpec(wizardId: string) {
  return request<Wizard>(
    "post",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/spec/confirm`,
  );
}

export async function createWritingTask(wizardId: string, nodeIds: string[]) {
  return request<WizardWritingTask>(
    "post",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/writing-tasks`,
    { node_ids: nodeIds },
  );
}

export async function getLatestWritingTask(wizardId?: string) {
  const query = wizardId ? `?wizard_id=${encodeURIComponent(wizardId)}` : "";
  return request<WizardWritingTask>("get", `/bid-wizard/writing-tasks/latest${query}`);
}

export async function getWritingTask(taskId: string) {
  return request<WizardWritingTask>("get", `/bid-wizard/writing-tasks/${encodeURIComponent(taskId)}`);
}

export async function listWritingSections(taskId: string) {
  return request<WizardSection[]>(
    "get",
    `/bid-wizard/writing-tasks/${encodeURIComponent(taskId)}/sections`,
  );
}

export async function getWritingSectionContent(taskId: string, nodeId: string) {
  return request<WizardSectionContent>(
    "get",
    `/bid-wizard/writing-tasks/${encodeURIComponent(taskId)}/sections/${encodeURIComponent(nodeId)}`,
  );
}

export async function markSectionWritten(taskId: string, nodeId: string) {
  return request<{ node_id: string; status: string; written_at: string }>(
    "post",
    `/bid-wizard/writing-tasks/${encodeURIComponent(taskId)}/sections/${encodeURIComponent(nodeId)}/written`,
  );
}

export async function regenerateWritingSection(taskId: string, nodeId: string) {
  return request<WizardWritingTask>(
    "post",
    `/bid-wizard/writing-tasks/${encodeURIComponent(taskId)}/sections/${encodeURIComponent(nodeId)}/regenerate`,
  );
}

export async function cancelWritingTask(taskId: string) {
  return request<WizardWritingTask>(
    "post",
    `/bid-wizard/writing-tasks/${encodeURIComponent(taskId)}/cancel`,
  );
}

export function wizardStreamUrl(taskId: string) {
  return `${API_BASE}/bid-wizard/writing-tasks/${encodeURIComponent(taskId)}/stream`;
}

/** 客户端素材上传端点完整地址（插件桥转发用，§5.6 material.upload）。
 * 由插件 C# HttpClient 直连 POST，必须是绝对地址：生产构建 API_BASE 为相对 `/api`，
 * 按页面 origin 补全；端点与页面本地上传同一条 POST /wizards/{id}/materials。 */
export function materialUploadUrl(wizardId: string) {
  const path = `${API_BASE}/bid-wizard/wizards/${encodeURIComponent(wizardId)}/materials`;
  return new URL(path, window.location.origin).toString();
}

/** 移除全部 AI 内容后的服务端状态回退（决策 31）：written → generated。 */
export async function resetWrittenSections(wizardId: string) {
  return request<{ reset_count: number }>(
    "post",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/sections/reset-written`,
  );
}

/** 跨任务取每个 node 的最新章节行（「重新写入 Word」批量动作的权威清单）。 */
export async function listLatestSections(wizardId: string) {
  return request<
    Array<{ task_id: string; node_id: string; title: string; status: string; word_count: number | null }>
  >("get", `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/sections/latest`);
}

// ---- 多轮追问（决策 32：追问侧栏；主动追问统一到问卷轮机制，反馈⑱）----

/** 追问侧栏提问（每轮一次 bid_wizard_qa 计费）。 */
export async function askSidebarQuestion(wizardId: string, question: string) {
  return request<{ answer: string }>(
    "post",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/qa/ask`,
    { question },
  );
}

/** 采纳追问问答对并入编写需求 supplementals（不计费）。 */
export async function adoptSidebarAnswer(wizardId: string, question: string, answer: string) {
  return request<Wizard>(
    "post",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/qa/adopt`,
    { question, answer },
  );
}

// ---- 应答口径（23 号 O3/O4）：AI 建议三态口径 + 口径卡，逐条确认后注入下游 ----

/** 生成口径建议（计费微任务）：tender_requirements+评分项对照素材索引逐项给三态建议，顺带口径卡。 */
export async function generateCapabilityMap(wizardId: string) {
  return request<Wizard>("post", `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/capability`);
}

/** 保存口径（不计费）：逐条确认/改判 + 口径卡，confirmed 注入下游 prompt。 */
export async function saveCapability(
  wizardId: string,
  payload: { items: WizardCapabilityItem[]; style_card?: WizardStyleCard | null },
) {
  return request<Wizard>(
    "put",
    `/bid-wizard/wizards/${encodeURIComponent(wizardId)}/capability`,
    payload,
  );
}

// ---- 审读-修订轮（23 号 O5）：一轮封顶，Reader 找问题、high/medium 章自动修订 ----

export interface ReviewEstimate {
  chapters: number;
  total_words: number;
  estimated_tokens: number;
  estimated_points: number | null;
}

/** 审读轮发起前预估（确认弹窗展示；实际按用量结算）。 */
export async function estimateReviewTask(taskId: string) {
  return request<ReviewEstimate>(
    "get",
    `/bid-wizard/writing-tasks/${encodeURIComponent(taskId)}/review-estimate`,
  );
}

/** 发起一轮 AI 审读：新建 action=review 的撰写任务（复用 write 队列与计费 kind）。 */
export async function createReviewTask(taskId: string) {
  return request<WizardWritingTask>(
    "post",
    `/bid-wizard/writing-tasks/${encodeURIComponent(taskId)}/review`,
  );
}

/** 继续修订（上轮审读发现但未及自动修订的章节）发起前预估（不通读全稿，费用低于完整审读）。 */
export async function estimateReviewContinue(taskId: string) {
  return request<ReviewEstimate>(
    "get",
    `/bid-wizard/writing-tasks/${encodeURIComponent(taskId)}/review-continue-estimate`,
  );
}

/** 继续修订剩余问题章节：新建 action=review_continue 的撰写任务（沿用上轮审读结论）。 */
export async function createReviewContinueTask(taskId: string) {
  return request<WizardWritingTask>(
    "post",
    `/bid-wizard/writing-tasks/${encodeURIComponent(taskId)}/review-continue`,
  );
}

export function wizardToken() {
  return getAccessToken();
}
