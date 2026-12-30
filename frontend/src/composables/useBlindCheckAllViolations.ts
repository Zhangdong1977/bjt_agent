/**
 * useBlindCheckAllViolations — 把一个任务的全部违规记录取回来（问题树要把它们按文档位置排，报告接口每项只带前几条）。
 *
 * 走 GET /tasks/{id}/violations（每页最多 500 条，按文档位置排）：先取第一页拿到 total，剩下的页并发取。
 * `total` 是报告给的违规总数（summary.total_violations）：为 0 时不发请求。
 */

import { shallowRef, toValue, watch, type MaybeRefOrGetter } from "vue";
import { BLIND_CHECK_VIOLATION_PAGE_LIMIT_MAX, getBlindCheckViolations } from "@/api/blindCheck";
import type { BlindCheckViolation } from "@/api/blindCheck";
import { apiErrorText } from "@/utils/apiError";

/** 同时发几个请求 */
const CONCURRENCY = 4;

export function useBlindCheckAllViolations(taskId: MaybeRefOrGetter<string>, total: MaybeRefOrGetter<number>) {
  // 上千条记录整体替换，不做逐层响应
  const violations = shallowRef<BlindCheckViolation[] | null>(null);
  const loading = shallowRef(false);
  const error = shallowRef("");
  /** 每次 load 递增：换了任务之后，旧请求回来也不许写状态 */
  let ticket = 0;

  async function load(): Promise<void> {
    const id = toValue(taskId);
    const mine = ++ticket;
    const isCurrent = () => mine === ticket;
    violations.value = null;
    error.value = "";
    if (!id || toValue(total) <= 0) {
      violations.value = [];
      return;
    }
    loading.value = true;
    try {
      const first = await getBlindCheckViolations(id, { offset: 0, limit: BLIND_CHECK_VIOLATION_PAGE_LIMIT_MAX });
      if (!isCurrent()) return;
      const collected: BlindCheckViolation[] = [...first.items];
      const pages = Math.ceil(Math.max(0, first.total - first.items.length) / BLIND_CHECK_VIOLATION_PAGE_LIMIT_MAX);
      const offsets = Array.from({ length: pages }, (_, index) => first.items.length + index * BLIND_CHECK_VIOLATION_PAGE_LIMIT_MAX);
      for (let start = 0; start < offsets.length; start += CONCURRENCY) {
        const batch = offsets.slice(start, start + CONCURRENCY);
        const results = await Promise.all(
          batch.map((offset) => getBlindCheckViolations(id, { offset, limit: BLIND_CHECK_VIOLATION_PAGE_LIMIT_MAX })),
        );
        if (!isCurrent()) return;
        for (const page of results) collected.push(...page.items);
      }
      // 排序键是全序（最后按 id），翻页之间不该重复；真重复了按 id 去重
      const seen = new Set<string>();
      violations.value = collected.filter((violation) => {
        if (seen.has(violation.id)) return false;
        seen.add(violation.id);
        return true;
      });
    } catch (err) {
      if (!isCurrent()) return;
      error.value = apiErrorText(err) || "加载问题列表失败，请稍后重试";
    } finally {
      if (isCurrent()) loading.value = false;
    }
  }

  watch(() => [toValue(taskId), toValue(total)] as const, () => void load(), { immediate: true });

  return { violations, loading, error, load };
}
