import apiClient from "@/api/client";

// ============================================================
// 批注文档（任务 20）：带批注的文档副本 + 锚点表。口径见后端 services/blind_check_annotate.py / blind_check_anchors.py
// ============================================================

/** 锚点种类：违规文字 / 整段（段落格式）/ 所在节第 1 段（页面设置）/ 页眉 / 页脚 / 第 1 段（文档属性） */
export type AnchorKind = "text" | "paragraph" | "section" | "header" | "footer" | "document";

/** 一处问题在文档里被标住的一个区间：两头各有一个预览书签（文档里 `_bc12a` 在区间起点前、`_bc12b` 在终点后）。 */
export interface AnnotationSpan {
  start: string;
  end: string;
  // 这段区间圈住的文字（去掉记号字符，最多 120 字；零长度标记为空）——插件在 Word 里按它找位置
  text: string;
}

/** 一处问题的锚点：落在文档的什么地方。 */
export interface AnnotationAnchor {
  violation_id: string;
  kind: AnchorKind;
  // main / header-1 / footer-2 / document …
  story: string;
  // 正文段序号（正文里的记录才有）
  paragraph_index: number | null;
  // 挂在哪一段正文上（问题树按它排序；节首 / 页眉页脚 / 文档级也有）
  anchor_paragraph: number | null;
  section_index: number | null;
  // 是否精确锚到违规文字（false = 按整段 / 整块标）
  precise: boolean;
  // 这条问题在 docx 里加了几条批注（0 = 因上限没加；预览书签照常有）
  comments: number;
  spans: AnnotationSpan[];
}

/** 批注文档的元数据 + 锚点表；与后端 schemas/blind_check_annotate.py 的 AnnotatedDocumentResponse 一致。 */
export interface AnnotatedDocumentMeta {
  task_id: string;
  // 下载时的文件名「<原名>.暗标检查批注.docx」
  file_name: string;
  size_bytes: number;
  // docx 里的批注总数（每个问题逐处一条）
  comment_count: number;
  // 定位到文档位置的问题数、其中加了批注的、没能定位的
  located_count: number;
  annotated_count: number;
  unlocated_count: number;
  // 因上限没加批注的问题数（预览书签还在）
  skipped_by_limit: number;
  // true = 文件是之前生成好的，这次没有重新生成
  cached: boolean;
  generated_at: string | null;
  // 这次调用生成的才有；拿已有文件时为 null
  generation_ms: number | null;
  // 锚点表：每处能定位的问题一条，按文档顺序
  anchors: AnnotationAnchor[];
}

function annotatedDocumentUrl(taskId: string): string {
  return `/blind-check/tasks/${encodeURIComponent(taskId)}/annotated-document`;
}

/** 生成（或取已生成的）批注文档并返回元数据与锚点表。任务完成后、检查发现问题时才有内容。
 *  错误：404 任务不存在 / 没有可批注的内容；409 检查还没完成；410 原文件或批注文件已归档下线；422 原文档读不了。 */
export async function createAnnotatedDocument(taskId: string): Promise<AnnotatedDocumentMeta> {
  const response = await apiClient.post<AnnotatedDocumentMeta>(annotatedDocumentUrl(taskId));
  return response.data;
}

/** 取批注文档的内容。接口要带登录态，不能用 `<a href>` / `window.open` 直接打开。 */
export async function fetchAnnotatedDocument(taskId: string): Promise<Blob> {
  const response = await apiClient.get<Blob>(annotatedDocumentUrl(taskId), { responseType: "blob" });
  return response.data;
}

/** @deprecated 改名了：这份文件现在既是下载件、也是页面预览的渲染源。 */
export const downloadAnnotatedDocument = fetchAnnotatedDocument;

/** 让浏览器把一段内容存成文件（文件名用服务端给的下载名）。 */
export function saveBlobAsFile(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.rel = "noopener";
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  // 过早回收会让部分浏览器拿不到文件
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
