/**
 * useAnnotatedDocument — 批注文档（任务 20）：生成（或取已生成的）批注文档，内容与锚点表一起交给报告页。
 *
 * 预览用它渲染、下载按钮用它存盘，所以在这里取一次、两处共用：
 *   POST /tasks/{id}/annotated-document 第一次调用时由服务端生成，之后拿同一份文件 → 元数据 + 锚点表；
 *   GET 同一个地址取文件内容（接口要带登录态，不能用 <a href> 直接打开）。
 * 任务 id 是响应式的：换了任务先清空；`enabled` 为真（任务完成、检查发现了问题）才去取。
 * 锚点表（每处问题落在文档的什么地方）跟着元数据一起回来；`withBlob` 为假时只取元数据不取文件内容
 * （插件面板不预览、不下载，只要锚点表里的文字去 Word 里定位）。
 */

import { shallowRef, toValue, watch, type MaybeRefOrGetter } from "vue";
import {
  createAnnotatedDocument,
  fetchAnnotatedDocument,
  type AnnotatedDocumentMeta,
} from "@/api/blindCheckAnnotate";
import { apiErrorText } from "@/utils/apiError";

/** 各状态码对应的文案；服务端给了可直接展示的 detail 时优先用它 */
const STATUS_TEXT: Record<number, string> = {
  404: "没有可批注的检查结果（检查没有发现问题，或任务不存在）",
  409: "检查还没完成，暂时不能生成批注文档",
  410: "原文档或批注文档已归档下线",
  422: "待检文档无法读取，不能生成批注文档",
};

function fallbackText(status: number | undefined): string {
  return (status !== undefined && STATUS_TEXT[status]) || "生成批注文档失败，请稍后重试";
}

/** 出错时取一句给人看的文案：JSON 错误体直接读 detail；下载那一步的错误体是 Blob，先读成文字 */
export async function annotateErrorText(err: unknown): Promise<string> {
  const response = (err as { response?: { status?: number; data?: unknown } } | null | undefined)?.response;
  const data = response?.data;
  if (data instanceof Blob) {
    try {
      const parsed: unknown = JSON.parse(await data.text());
      const detail = (parsed as { detail?: unknown } | null)?.detail;
      if (typeof detail === "string" && detail.trim()) return detail;
    } catch {
      // 错误体不是 JSON：按状态码给文案
    }
    return fallbackText(response?.status);
  }
  return apiErrorText(err) || fallbackText(response?.status);
}

export function useAnnotatedDocument(
  taskId: MaybeRefOrGetter<string>,
  enabled: MaybeRefOrGetter<boolean>,
  { withBlob = true }: { withBlob?: boolean } = {},
) {
  // 元数据里的锚点表可能上千条、文件是 Blob：都整体替换、不逐层响应
  const meta = shallowRef<AnnotatedDocumentMeta | null>(null);
  const blob = shallowRef<Blob | null>(null);
  const loading = shallowRef(false);
  const error = shallowRef("");
  /** 每次 load 递增：换了任务之后，旧请求回来也不许写状态 */
  let ticket = 0;

  function reset(): void {
    ticket += 1;
    meta.value = null;
    blob.value = null;
    error.value = "";
    loading.value = false;
  }

  async function load(): Promise<void> {
    const id = toValue(taskId);
    if (!id) return;
    const mine = ++ticket;
    const isCurrent = () => mine === ticket;
    loading.value = true;
    error.value = "";
    try {
      // 第一次请求时服务端在这里生成批注文档
      const data = await createAnnotatedDocument(id);
      if (!isCurrent()) return;
      // 只要锚点表的（插件面板：不用预览、不下载）不取文件内容
      if (!withBlob) {
        meta.value = data;
        return;
      }
      const file = await fetchAnnotatedDocument(id);
      if (!isCurrent()) return;
      meta.value = data;
      blob.value = file;
    } catch (err) {
      if (!isCurrent()) return;
      error.value = await annotateErrorText(err);
    } finally {
      if (isCurrent()) loading.value = false;
    }
  }

  watch(
    () => [toValue(taskId), toValue(enabled)] as const,
    ([id, on], old) => {
      if (!on) {
        reset();
        return;
      }
      // 换了任务、或者从「不能取」变成「能取」
      if (!old || old[0] !== id || !old[1]) {
        reset();
        void load();
      }
    },
    { immediate: true },
  );

  return { meta, blob, loading, error, load, reset };
}
