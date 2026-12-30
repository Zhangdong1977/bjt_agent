/**
 * 官方方案（按省选择，市县方案在所属省的下面）的数据约定与接口函数（任务 09）。
 *
 * 与后端 `backend/schemas/blind_check_official.py` 对应，两处要一起改
 * （doc/workspace/49-blind-check-web-scheme.md §二 决定 7）。
 *
 * 官方方案库随代码走（`docs/blind_check_rules/`），服务端运行时读文件、不建表；三个接口都是只读、不调 AI、不扣积分。
 * 检查项就是方案化流程的 CheckItem（source.kind = official）；「使用这个方案」时把它们变成提交形态 CheckItemInput[]，
 * 交给检查项编辑器，之后与粘贴 / 上传要求走同一条路。
 *
 * 官方方案不等于某个项目的要求：不少官方文件把具体格式委托给招标文件或交易中心的配套文件，页面上仍以项目招标文件为准。
 */
import apiClient from "@/api/client";
import type { CheckItem, CheckItemInput, SupportMode } from "@/api/blindCheckScheme";

/** 未导入的原因键（与后端 services/blind_check_official_schemes.REASON_LABELS 同一套） */
export type OfficialReason =
  | "unmapped" // 对不上检测项目录
  | "legacy_item" // 只对得上已停用的旧口径检测项
  | "value_gap" // 取值无法规范化
  | "conflict" // 同一检测项在本方案里有两行且取值不同（留了先出现的那一行）
  | "duplicate" // 与前面一行是同一检测项、同一取值，已并入
  | "empty" // 要求留空（由招标人在招标文件里填）
  | "bad_level" // 「等级」列写了别的内容（官方方案的检查项不分等级，这一列不写）
  | "too_long" // 要求或出处超出检查项的字段上限
  | "limit"; // 超过一次检查的条数上限

/** 省份下拉里的一项 */
export interface OfficialProvince {
  province: string;
  /** 官方链接表里的省份序号（方案 id 的前半段，如 05） */
  seq: number;
  /** 该省可选的方案数 */
  scheme_count: number;
  /** 整体采集状态（已提取 / 部分提取……） */
  status: string;
  /** 该省全部可选方案的可导入检查项总数 */
  import_count: number;
}

/** 有可选方案的省（按省份序号排序） */
export interface OfficialProvincesResponse {
  provinces: OfficialProvince[];
}

/** 一条可选的官方方案（摘要：列表与详情共用） */
export interface OfficialSchemeSummary {
  id: string;
  province: string;
  seq: number;
  title: string;
  /** 发起检查时用的方案名（省份 + 标题） */
  name: string;
  doc_no: string;
  issuer: string;
  published_on: string;
  effective_on: string;
  valid_until: string;
  scope: string;
  /** 征求意见稿：正式印发后数值与后果可能变化 */
  draft: boolean;
  status: string;
  /** md「来源类别」原文（省级专门文件 / 省级示范文本 / 市级文件……） */
  source_kind: string;
  /** 地市 / 区县文件（来源类别是市级写法，或行政层级是 市级 / 区县级 / 项目层面） */
  is_city: boolean;
  /** 行政层级（国家级 / 省级 / 市级 / 区县级 / 项目层面）；首轮的省级方案没有这个字段，是空串 */
  admin_level: string;
  /** 适用地区全称（如「广东省潮州市」）；省级方案是空串 */
  region: string;
  /** 只针对单个项目的公告（行政层级是「项目层面」）：要求不通用，仅供参考 */
  is_project: boolean;
  /** text（文字层）/ ocr（整份 OCR）/ mixed */
  text_kind: string;
  /** 取回的文本全部或部分来自 OCR：数值以两次识别一致为准，仍建议对照原件 */
  ocr_sourced: boolean;
  source_url: string;
  collected_at: string;
  /** 可导入的检查项数 */
  item_count: number;
  /** 未导入的行数（带原因，见详情） */
  skipped_count: number;
  /** 检查项表里的行数 = item_count + skipped_count */
  row_count: number;
  /** 采集时登记的待复核事项数 */
  needs_review_count: number;
}

/** 命中方式（与后端 schemas/blind_check_official.OfficialSchemeListResponse.match_mode 对应） */
export type OfficialMatchMode =
  | "exact" // 每个词都在每个列出的方案里完全一致地出现
  | "fuzzy" // 有的词是近似对上的（错字、跳过的字），或者一个词是切开两段才对上的
  | "partial"; // 没有方案对上全部词，列出的是对上了其中一部分的

/** 列表里的一条方案（不带检查项）：摘要之外带关键字命中的区间 */
export interface OfficialSchemeListItem extends OfficialSchemeSummary {
  /**
   * 字段名（title / doc_no / issuer / scope / region）→ 原文里命中的区间 [起, 止)，止点不含；
   * 完全一致时是该字段的每一处，近似命中时是那一段。没有关键字、或这个字段没命中时没有这个键。
   */
  highlights: Record<string, Array<[number, number]>>;
}

/** 按省筛选 + 关键字模糊检索（多个词是与的关系；容忍错字、跳过的字；按相关性从高到低）后的方案列表 */
export interface OfficialSchemeListResponse {
  items: OfficialSchemeListItem[];
  total: number;
  province: string | null;
  keyword: string | null;
  /** 没有关键字或没有结果时是 exact */
  match_mode: OfficialMatchMode;
}

export interface OfficialSchemeListQuery {
  /** 省名，完全一致；不传 = 全部 */
  province?: string | null;
  /** 关键字：按空白与标点分成多个词，每个词都要对上；空格、全半角、标点、大小写都不敏感 */
  keyword?: string | null;
}

/** 一段文字里的一小块：``hit`` 是不是关键字命中的部分 */
export interface TextPart {
  text: string;
  hit: boolean;
}

/** 把一段文字按命中的区间切开（区间是这段文字的下标，可以乱序、可以重叠）；没有区间就是整段。 */
export function splitBySpans(text: string, spans?: Array<[number, number]> | null): TextPart[] {
  const parts: TextPart[] = [];
  let cursor = 0;
  for (const [start, end] of [...(spans ?? [])].sort((left, right) => left[0] - right[0])) {
    const from = Math.max(cursor, start);
    const to = Math.max(from, end);
    if (from > cursor) parts.push({ text: text.slice(cursor, from), hit: false });
    if (to > from) parts.push({ text: text.slice(from, to), hit: true });
    cursor = to;
  }
  if (cursor < text.length || !parts.length) parts.push({ text: text.slice(cursor), hit: false });
  return parts;
}

/** 检查项表里没进检查项的一行，带原因 */
export interface OfficialSkippedRow {
  /** 表内行号（从 1 起，不含表头） */
  row: number;
  group: string;
  label: string;
  value: string;
  /** 「等级」列原文；检查项表不写这一列，正常是空串（写了别的内容而未导入的行原样带出来） */
  level: string;
  reason: OfficialReason;
  /** 原因的中文名 */
  reason_label: string;
  /** 给人看的说明（采集时登记的说明、与第几行冲突……） */
  detail: string;
}

/**
 * 一条可导入的检查项：check 是完整形态（与发起接口规范化出来的同一套字段），另带界面要用的几样。
 * 官方方案的检查项不分等级：每一条都是废标项（check.level = fatal、check.level_source = scheme）。
 */
export interface OfficialItem {
  row: number;
  check: CheckItem;
  /** 判定方式：界面上的「能否自动检查」 */
  support_mode: SupportMode;
  /** 出处引文是怎么对上的：segment = 收窄到引文里的一小段；line = 整条引文；none = 没对上，出处留空 */
  quote_match: "segment" | "line" | "none";
}

/** 原文里写明后果的句子（JSON level_basis）：只给界面展示（检查项不分等级，等级不从它来，也不显示它带的等级） */
export interface OfficialLevelBasis {
  /** 采集时登记的原文处理口径（废标项 / 一般项 / 信息）；界面不显示 */
  level: string;
  quote: string;
  where: string;
}

export interface OfficialReviewNote {
  what: string;
  detail: string;
}

export interface OfficialMissingFile {
  what: string;
  problem: string;
}

export interface OfficialQuoteLine {
  /** 位置标注（如「第九章 技术标 二、（二）5.排版要求」） */
  where: string;
  text: string;
}

/** 一条可选的官方方案：元数据 + 检查项 + 未导入清单 + 原文里写明后果的句子 + 待复核事项 + 原文引文 */
export interface OfficialSchemeDetail extends OfficialSchemeSummary {
  /** md 的「录入说明」 */
  entry_note: string;
  /** JSON 的 notes（日期口径、来源说明……） */
  notes: string;
  items: OfficialItem[];
  skipped: OfficialSkippedRow[];
  level_basis: OfficialLevelBasis[];
  needs_review: OfficialReviewNote[];
  quotes: OfficialQuoteLine[];
  missing_files: OfficialMissingFile[];
  /** 未导入原因键 → 中文名 */
  reason_labels: Record<string, string>;
}

/** 省份下拉：只列有可选方案的省。 */
export async function getOfficialSchemeProvinces(): Promise<OfficialProvincesResponse> {
  const response = await apiClient.get("/blind-check/scheme/official/provinces");
  return response.data as OfficialProvincesResponse;
}

/** 官方方案列表：按省筛选 + 关键字模糊检索，按相关性从高到低；每条带可导入数、未导入数与命中高亮区间。没有匹配时是空列表。 */
export async function getOfficialSchemes(query: OfficialSchemeListQuery = {}): Promise<OfficialSchemeListResponse> {
  const response = await apiClient.get("/blind-check/scheme/official", { params: query });
  return response.data as OfficialSchemeListResponse;
}

/** 一条官方方案的详情（元数据 + 检查项 + 未导入清单）。方案 id 不存在时 404。 */
export async function getOfficialScheme(schemeId: string): Promise<OfficialSchemeDetail> {
  const response = await apiClient.get(`/blind-check/scheme/official/${encodeURIComponent(schemeId)}`);
  return response.data as OfficialSchemeDetail;
}

/** 「使用这个方案」交给检查项编辑器的检查项：提交形态（只带要求原文 raw，不带机器值与等级），服务端发起时会重新规范化。 */
export function officialItemsToInput(items: OfficialItem[]): CheckItemInput[] {
  return items.map(({ check }) => ({
    group_key: check.group_key,
    item_key: check.item_key,
    raw: check.raw ?? null,
    note: check.note ?? null,
    enabled: check.enabled ?? true,
    source: { ...check.source },
  }));
}
