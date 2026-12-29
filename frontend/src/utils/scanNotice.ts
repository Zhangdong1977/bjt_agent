/**
 * 文档扫描件提示（2026-11-28 复盘 §6.3）。
 *
 * 扫描件 PDF（每页一张整页图、没有文本层）在解析期不产出文本，审查时靠对页图做 OCR，
 * 识别耗时与耗点都明显更高（复盘实测 OCR 占这类任务成本的 73~93%）。解析器把判定结果
 * 写在 `documents.source_metadata.scan_detection`（见 backend/parsers/scan_detection.py），
 * 文档列表据此出提示。
 *
 * 判定字段不是 types/index.ts 里的正式类型（那是无约束的 `Record<string, unknown>`），
 * 所以这里自己声明形状并做收窄，取不到就当"非扫描件"——提示是增益，不能因为字段缺失报错。
 */
import { useBillingStore } from "@/stores/billing";

export interface ScanDetection {
  total_pages: number;
  no_text_pages: number;
  no_text_pages_with_image: number;
  longest_no_text_run: number;
  is_scanned: boolean;
}

export const SCANNED_PDF_NOTICE =
  '检测到扫描件（无文本层），审查时需逐页识别图片文字，识别耗时与耗积分较高';

/** 私有云形态（billing_mode=private_cloud）：图片识别扣的是企业 OCR 次数池，没有「积分」。 */
const SCANNED_PDF_NOTICE_PRIVATE =
  '检测到扫描件（无文本层），审查时需逐页识别图片文字，识别耗时与耗 OCR 次数较高';

function noticeBase(): string {
  // 与 components/billing/recharge.ts 同一做法：pinia 已在应用入口 install，函数内取 store 即可
  try {
    // 延迟 require 不合适（ESM），直接在调用处 import；放 try 内防御 store 未就绪的极端场景
    return useBillingStore().privateCloud ? SCANNED_PDF_NOTICE_PRIVATE : SCANNED_PDF_NOTICE;
  } catch {
    return SCANNED_PDF_NOTICE;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

function countOf(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : 0;
}

/** 取文档的扫描件判定；没有或形状不对返回 null。逐字段收窄，不做整对象断言。 */
export function scanDetectionOf(doc: {
  source_metadata?: Record<string, unknown> | null;
}): ScanDetection | null {
  const raw = doc.source_metadata?.scan_detection;
  if (!isRecord(raw) || typeof raw.is_scanned !== 'boolean') return null;
  return {
    total_pages: countOf(raw.total_pages),
    no_text_pages: countOf(raw.no_text_pages),
    no_text_pages_with_image: countOf(raw.no_text_pages_with_image),
    longest_no_text_run: countOf(raw.longest_no_text_run),
    is_scanned: raw.is_scanned,
  };
}

/** 是否应显示扫描件提示：只有已判定为扫描件才提示。 */
export function isScannedPdf(doc: {
  source_metadata?: Record<string, unknown> | null;
}): boolean {
  return scanDetectionOf(doc)?.is_scanned === true;
}

/** 提示文案（带上页数，让用户知道规模）。 */
export function scannedPdfNotice(doc: {
  source_metadata?: Record<string, unknown> | null;
}): string {
  const base = noticeBase();
  const detection = scanDetectionOf(doc);
  if (detection && detection.total_pages > 0) {
    return `${base}（约 ${detection.no_text_pages}/${detection.total_pages} 页为图片）`;
  }
  return base;
}
