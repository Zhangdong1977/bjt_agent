/**
 * 检查方案（方案化流程）的数据约定与接口函数。
 *
 * 与后端 `backend/schemas/blind_check_scheme.py` 对应，两处要一起改
 * （doc/workspace/49-blind-check-web-scheme.md §4.8）。
 *
 * 口径：一条检查项 = 检测项目录里的检测项（group_key + item_key）+ 要求原文 raw + 是否启用 + 出处。
 * 机器值 value / 展示串 display 只由服务端规范化得到；页面只提交 raw，不自己算。
 * 检查项不分等级（2026-12-23 起）：不符合任一项即属废标情形，页面不选、不显示等级，提交的形态里也没有等级；
 * 服务端给每一条都记 fatal / scheme。
 */
import apiClient from "@/api/client";
import { getFileExtension, uploadFilenameWarning } from "@/utils/uploadValidation";
import type { AxiosProgressEvent } from "axios";

/** 方案来源：官方方案 / 粘贴要求 / 上传要求文档 */
export type SchemeSourceKind = "official" | "paste" | "upload";

/** 检查项等级（旧口径：废标项 / 一般项 / 信息）。检查项不分等级后新任务一律是 fatal；
 *  这个类型只为读结果里的等级字段（违规记录、逐项结果、汇总）留着 */
export type ItemLevel = "fatal" | "normal" | "info";

/** 等级怎么来的（旧口径：官方文件写明 / 检测项目录默认 / 用户改的）。检查项不分等级后新任务一律是 scheme
 *  （官方方案的检查项按废标项计）；official / default / user 两个值只为读旧任务的方案快照与结果留着 */
export type LevelSource = "official" | "default" | "user" | "scheme";

/** 检测项按什么方式判定；界面上的「能否自动检查」看它 */
export type SupportMode = "deterministic" | "heuristic" | "semantic" | "image" | "layout";

/** 判定方式的中文名（「能否自动检查」那一栏） */
export const SUPPORT_MODE_LABELS: Record<SupportMode, string> = {
  deterministic: "自动检查",
  heuristic: "规则检查",
  semantic: "AI 判定",
  image: "看图判定",
  layout: "排版后判定",
};

/** 粘贴要求一次最多多少字（与后端 REQUIREMENT_TEXT_MAX_LENGTH 一致） */
export const REQUIREMENT_TEXT_MAX_LENGTH = 50000;

export interface CheckItemSource {
  kind: SchemeSourceKind;
  /** official：官方方案库里的方案 id（如 07-1） */
  scheme_id?: string | null;
  /** 要求的原文出处（逐字） */
  quote?: string | null;
  /** 位置（第 N 页 第 X 条 / 第 N 段） */
  where?: string | null;
}

/** 页面提交的一条检查项：不带机器值，服务端规范化后补齐 */
export interface CheckItemInput {
  group_key: string;
  item_key: string;
  /** 要求原文；空 = 未设置 */
  raw?: string | null;
  /** 要求的补充说明（如「图形、表格除外」）；给人看，不参与判定 */
  note?: string | null;
  enabled?: boolean;
  source: CheckItemSource;
}

/** 一条检查项的完整形态（解析结果、方案快照里存的就是它） */
export interface CheckItem extends CheckItemInput {
  group_label: string;
  label: string;
  /** 规范化机器值；null = 未设置 */
  value: unknown;
  /** 规范化展示串；空串 = 未设置 */
  display: string;
  /** 取值继承自哪一项；没有继承为 null */
  inherit_from: string[] | null;
  /** 服务端规范化时不阻塞的提示 */
  warnings?: string[];
}

/** 用确认过的检查项发起一次检查 */
export interface SchemeStartRequest {
  document_id: string;
  name: string;
  source_kind: SchemeSourceKind;
  official_scheme_id?: string | null;
  /** paste / upload：用户确认时所依据的要求原文 */
  requirement_text?: string | null;
  items: CheckItemInput[];
  /** 任务来源（任务 23）：web 端上传发起缺省 "web"；插件面板导出当前文档上传后发起传 "plugin"。
   *  只认这两个值；旧流程的 plugin_legacy 只由旧创建接口产生，不能在这里传。 */
  channel?: SchemeStartChannel;
}

/** 发起接口能指定的任务来源 */
export type SchemeStartChannel = "web" | "plugin";

// ---------------------------------------------------------------------------
// 粘贴要求解析 / 编辑校验 / 检测项目录（任务 05）
// ---------------------------------------------------------------------------

/** 没能变成检查项的原句：原样带回给用户看，不带过 */
export interface UnparsedSentence {
  text: string;
  /** 为什么没成检查项（对不上目录 / 取值无法规范化 / 没识别成检查项……） */
  reason?: string;
  where?: string | null;
}

/** 粘贴解析的结果。一条都解析不出也是正常响应（items 为空、unparsed 列出原句） */
export interface SchemeParseResponse {
  items: CheckItem[];
  unparsed: UnparsedSentence[];
  /** 整体说明（AI 结果里有不采信的、另有几句没识别成检查项……） */
  notes?: string[];
}

/** 一条没通过规范化的检查项；index 是它在提交的 items 里的下标 */
export interface SchemeItemError {
  index: number;
  message: string;
}

/** 一对同时生效、要求互相矛盾的检查项（任务 11），如「不允许设置页码」与「页码对齐方式」。
 *  只是提示：发起检查不因此拒绝，由用户决定停用哪一项。index 是它在提交的 items 里的下标。 */
export interface SchemeConflict {
  index_a: number;
  index_b: number;
  /** 「分组.检测项」，如 pagesetup.no_page_number */
  key_a: string;
  key_b: string;
  /** 为什么冲突、建议怎么办（可直接展示） */
  message: string;
  /** 建议停用的那一条（下标与「分组.检测项」）；null 表示两项只能留一个、按招标原文定 */
  disable_index: number | null;
  disable_key: string | null;
}

/** 编辑校验的结果：通过的检查项（保持提交的相对顺序）+ 没通过的逐项错误 + 同时生效的矛盾项 */
export interface SchemeValidateResponse {
  items: CheckItem[];
  errors: SchemeItemError[];
  /** 互相矛盾的检查项对。旧版服务端不返回这个字段，按没有冲突处理 */
  conflicts?: SchemeConflict[];
}

/** 枚举型检测项的一个可选项 */
export interface CatalogOption {
  value: string | number | boolean | null;
  label: string;
}

/** 检测项目录里的一个检测项 */
export interface SchemeCatalogItem {
  group_key: string;
  group_label: string;
  item_key: string;
  label: string;
  aliases?: string[] | null;
  /** select / num / check / font / textarea */
  field_type?: string | null;
  unit?: string | null;
  options?: CatalogOption[] | null;
  /** 目录里登记的旧口径等级；检查项不分等级后页面不再用它（新加的检查项也按废标项计） */
  default_level: ItemLevel;
  support_mode: SupportMode;
  help?: string | null;
}

/** 检测项目录的一个分组 */
export interface SchemeCatalogGroup {
  key: string;
  label: string;
  items: SchemeCatalogItem[];
}

/** 检测项目录（只读；旧口径与隐藏的检测项不在其中） */
export interface SchemeCatalogResponse {
  groups: SchemeCatalogGroup[];
}

/** 粘贴的要求原文 → 检查项 + 未解析的原句。调一次 AI，不扣积分。 */
export async function parseBlindCheckRequirement(requirementText: string): Promise<SchemeParseResponse> {
  const response = await apiClient.post("/blind-check/scheme/parse", { requirement_text: requirementText });
  return response.data as SchemeParseResponse;
}

/** 编辑后的检查项 → 规范化结果 + 逐项错误。纯服务端计算，不调 AI。 */
export async function validateBlindCheckSchemeItems(items: CheckItemInput[]): Promise<SchemeValidateResponse> {
  const response = await apiClient.post("/blind-check/scheme/validate", { items });
  return response.data as SchemeValidateResponse;
}

/** 检测项目录：「添加检查项」的选项与每项「能否自动检查」的依据。 */
export async function getBlindCheckSchemeCatalog(): Promise<SchemeCatalogResponse> {
  const response = await apiClient.get("/blind-check/scheme/catalog");
  return response.data as SchemeCatalogResponse;
}

// ---------------------------------------------------------------------------
// 上传要求文档解析（任务 10）
// ---------------------------------------------------------------------------

/** 上传要求文档支持的类型（与后端 SCHEME_DOC_EXTENSIONS 一致） */
export type SchemeDocKind = "docx" | "pdf" | "txt";

const SCHEME_DOC_EXTENSIONS: readonly SchemeDocKind[] = ["docx", "pdf", "txt"];

/** 上传要求文档的大小上限（与后端 SCHEME_DOC_MAX_BYTES 一致）：30 MB */
export const SCHEME_DOC_MAX_BYTES = 30 * 1024 * 1024;

/** 上传解析整个请求的超时：5 分钟。后端各块 AI 解析另有 240 秒的总时限，这里留出上传与抽文字的余量 */
export const SCHEME_DOC_PARSE_TIMEOUT_MS = 300_000;

/** 定位到的一处暗标相关章节（docx / txt 是段落区间，pdf 是页区间） */
export interface SchemeDocRegion {
  /** 区间标签：「第 12 段」「第 12～48 段」「第 3～5 页」 */
  label: string;
  /** 这一处定位到的非空白字符数 */
  chars: number;
  /** 相关度：暗标词与格式要求词的命中加权累计，越大越相关 */
  relevance: number;
  /** 这一处有没有交给 AI 解析（定位到的处数超过上限时，相关度低的几处不解析） */
  parsed: boolean;
}

/** 上传的要求文档本身：抽出了多少文字、定位到哪几处、有没有截断 */
export interface SchemeDocumentInfo {
  filename: string;
  kind: SchemeDocKind;
  /** pdf 的页数；docx / txt 为 null */
  pages: number | null;
  /** docx / txt 的非空段数；pdf 为 null */
  paragraphs: number | null;
  /** 抽出的非空白字符数 */
  chars: number;
  /** 疑似扫描件：没有文字层的页占到两成以上（占到六成以上时接口直接返回 422，不会出现在响应里） */
  likely_scanned: boolean;
  /** pdf：没有文字层的页数；docx / txt 为 null */
  pages_without_text: number | null;
  /** docx：从文本框里读进来的段数；pdf / txt 为 null */
  text_box_paragraphs: number | null;
  /** 是否定位到暗标相关章节。false 时 items / unparsed 都为空，notes 里有一句说明 */
  located: boolean;
  /** 定位到的区间，按文档顺序 */
  regions: SchemeDocRegion[];
  /** 定位到的内容超过解析上限：只解析了相关度最高的几处，可能有遗漏 */
  truncated: boolean;
}

/** 上传要求文档的解析结果：items / unparsed / notes 与粘贴解析同一套
 *  （source.kind 为 upload，source.where 是「第 N 段」或「第 N 页」）；
 *  另带文档信息 document 与定位到的原文 requirement_text——发起检查时作为 requirement_text 存进方案快照。
 *  没定位到暗标要求也是正常响应（document.located 为 false、items 为空）。 */
export interface SchemeDocumentParseResponse extends SchemeParseResponse {
  document: SchemeDocumentInfo;
  /** 定位到并实际解析的原文，按文档顺序；没定位到时为空串 */
  requirement_text: string;
}

export interface SchemeDocumentParseOptions {
  /** 上传进度（只管上传那一段；之后的解析是服务端同步做的，没有进度） */
  onUploadProgress?: (event: AxiosProgressEvent) => void;
  /** 取消（AbortController.signal）：上传或等待解析时都可以取消 */
  signal?: AbortSignal;
}

/** 选文件阶段的本地校验（与后端同一口径）：只收 docx / pdf / txt、30 MB 以内，文件名沿用审查上传的校验。
 *  返回提示文案；合法时返回 null。 */
export function blindCheckRequirementDocWarning(file: File): string | null {
  const ext = getFileExtension(file.name);
  if (ext === "doc") {
    return `「${file.name}」是 .doc（Word 97-2003）旧版格式，暂不支持。请用 Word 打开后另存为 .docx，或导出为 PDF 后重新上传`;
  }
  if (!SCHEME_DOC_EXTENSIONS.includes(ext as SchemeDocKind)) {
    return `暂不支持 ${ext || "未知"} 格式，请上传 DOCX、PDF 或 TXT 文件`;
  }
  if (file.size > SCHEME_DOC_MAX_BYTES) {
    return (
      `「${file.name}」大小为 ${(file.size / 1024 / 1024).toFixed(1)} MB，上传要求文档最大支持 30 MB；` +
      "扫描件 PDF 往往这么大，本期不支持扫描件，可以直接把要求文字粘贴进来"
    );
  }
  return uploadFilenameWarning(file.name);
}

/** 上传暗标要求文档（甚至整本招标文件）→ 检查项 + 未解析的原句（multipart，同步接口，不扣积分）。
 *  后端先定位暗标相关章节，再分块交给 AI 解析后合并；文档不落库。
 *  错误：400 文件名 / 文件头与扩展名不符、413 超过大小上限、415 类型不符、422 扫描件 / 读不到文字 /
 *  没定位到暗标要求之外的解析失败、502 / 503 / 504 AI 调用失败或超时——detail 都是可直接展示的文案。
 *  超时 5 分钟（可由调用方的 signal 提前取消；取消时抛 axios 的 CanceledError）。 */
export async function parseBlindCheckRequirementDocument(
  file: File,
  options: SchemeDocumentParseOptions = {},
): Promise<SchemeDocumentParseResponse> {
  const warning = blindCheckRequirementDocWarning(file);
  if (warning) throw new Error(warning);

  const formData = new FormData();
  formData.append("file", file);
  const response = await apiClient.post<SchemeDocumentParseResponse>("/blind-check/scheme/parse-document", formData, {
    // 必须显式给 multipart：apiClient 实例默认的 Content-Type 是 application/json，
    // axios 1.x 遇到「JSON 头 + FormData」会把表单转成 JSON（文件丢失）。这里不带 boundary，由浏览器补。
    headers: { "Content-Type": "multipart/form-data" },
    onUploadProgress: options.onUploadProgress,
    signal: options.signal,
    timeout: SCHEME_DOC_PARSE_TIMEOUT_MS,
  });
  return response.data;
}
