/**
 * useBlindCheckReport — 暗标检查报告页的状态机（任务 08）。
 *
 * 一个任务从打开到出报告的全过程，给 components/blind-check/BlindCheckReport.vue 用：
 *   读任务（GET /tasks/{id}）→ 未结束：接进度流（useBlindCheckStream），流的重连耗尽后降级为
 *   轮询 → 终态：完成就拉报告（GET /tasks/{id}/report），失败 / 取消给出可读文案。
 *
 * - 任务 id 是响应式的：切换任务时先断开旧的流、停掉旧的轮询，再读新任务；
 * - 组件卸载时同样收尾（流在 useBlindCheckStream 里自己断，轮询在这里停）；
 * - 404（任务不存在或不是本人的）单独成一个状态；其它读不到任务的情况给「重试」。
 */

import { computed, onBeforeUnmount, onMounted, reactive, ref, toValue, watch, type MaybeRefOrGetter } from "vue";
import { cancelBlindCheckTask, getBlindCheckReport, getBlindCheckTask } from "@/api/blindCheck";
import type { BlindCheckReport, BlindCheckTask } from "@/api/blindCheck";
import { apiErrorText } from "@/utils/apiError";
import {
  isBlindCheckTerminal,
  pollBlindCheckTaskUntilTerminal,
  useBlindCheckStream,
  type BlindCheckStreamEvent,
} from "@/composables/useBlindCheckStream";

/**
 * 页面所处的状态：
 * loading 读任务中 · running 进行中（显示进度）· completed 已结束（显示报告）
 * failed / cancelled / not_found（404）各自一个状态区 · error 其它读不到任务的情况（可重试）
 */
export type BlindCheckReportPhase =
  | "loading"
  | "running"
  | "completed"
  | "failed"
  | "cancelled"
  | "not_found"
  | "error";

/** 进度：阶段 + 已检查几项 + 最近判完的那一项。流上的 status（running）事件逐条刷新 */
export interface BlindCheckProgress {
  /** engine_started → document_loaded → classified → item_checked；空 = 还没开始 */
  phase: string;
  checkedCount: number;
  total: number;
  /** 最近判完的检测项名称 */
  currentLabel: string;
  currentItemStatus: string;
  currentViolationCount: number;
  paragraphCount: number | null;
  sectionCount: number | null;
  bodyParagraphs: number | null;
  headingParagraphs: number | null;
  /** 模型研判类检查项（phase=model_checking）：已处理 / 总块数；其它阶段为 null */
  checkedChunks: number | null;
  totalChunks: number | null;
}

function emptyProgress(): BlindCheckProgress {
  return {
    phase: "",
    checkedCount: 0,
    total: 0,
    currentLabel: "",
    currentItemStatus: "",
    currentViolationCount: 0,
    paragraphCount: null,
    sectionCount: null,
    bodyParagraphs: null,
    headingParagraphs: null,
    checkedChunks: null,
    totalChunks: null,
  };
}

function text(value: unknown): string {
  return typeof value === "string" ? value : value === null || value === undefined ? "" : String(value);
}

function num(value: unknown): number {
  const parsed = typeof value === "number" ? value : Number(value);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
}

function numOrNull(value: unknown): number | null {
  return value === null || value === undefined ? null : num(value);
}

function statusOf(err: unknown): number | undefined {
  return (err as { response?: { status?: number } } | null)?.response?.status;
}

/** 取消原因 → 给人看的一句话（与服务端 blind_check_cancel.CANCEL_MESSAGES 同义） */
export const CANCEL_REASON_TEXT: Record<string, string> = {
  user: "检查已取消",
  session_closed: "页面已关闭，检查已中止",
  snapshot_stale: "文档内容已变化，本次检查已中止，请重新发起检查",
  document_switched: "文档已切换，本次检查已中止，请重新发起检查",
};

/** 进度条走的是「已检查 N / M 项」；一项都还没判完时没有比例 */
export const ITEM_STATUS_TEXT: Record<string, string> = {
  passed: "通过",
  failed: "不通过",
  needs_confirmation: "需人工确认",
  not_supported: "暂不支持",
  not_applicable: "不适用",
  skipped: "未检查",
};

/** 阶段的一句话说明（不含「已检查 N / M 项」，那一句单独显示） */
export function blindCheckStageText(progress: BlindCheckProgress, status: string): string {
  if (status === "created" || status === "waiting_for_document") return "已提交，等待开始检查…";
  switch (progress.phase) {
    case "engine_started":
      return "正在读取文档…";
    case "document_loaded":
      return `文档已读入（${num(progress.paragraphCount)} 段 / ${num(progress.sectionCount)} 节），正在识别标题与正文…`;
    case "classified":
      return `已识别正文 ${num(progress.bodyParagraphs)} 段、标题 ${num(progress.headingParagraphs)} 段，开始逐项检查…`;
    case "item_checked":
      return "正在逐项检查…";
    case "model_checking": {
      // 调模型的检查项（如投标人名称）按块研判，比逐项检查慢得多：把块进度显示出来
      const done = progress.checkedChunks;
      const all = progress.totalChunks;
      return done !== null && all
        ? `正在用 AI 研判（第 ${num(done)} / ${num(all)} 块）…`
        : "正在用 AI 研判…";
    }
    default:
      return "正在检查…";
  }
}

const EARLIER_PHASES = new Set(["engine_started", "document_loaded", "classified"]);

export function useBlindCheckReport(taskId: MaybeRefOrGetter<string>) {
  const id = computed(() => toValue(taskId));
  const currentId = (): string => id.value;

  const task = ref<BlindCheckTask | null>(null);
  const phase = ref<BlindCheckReportPhase>("loading");
  const progress = reactive<BlindCheckProgress>(emptyProgress());
  /** 进度从哪来：stream 进度流 / polling 轮询（流的重连耗尽后） */
  const progressSource = ref<"stream" | "polling">("stream");
  const report = ref<BlindCheckReport | null>(null);
  const reportLoading = ref(false);
  /** 失败 / 取消的原因文案 */
  const errorText = ref("");
  const cancelReason = ref("");
  /** 读任务 / 拉报告 / 取消检查失败时的文案（各自的「重试」用） */
  const loadError = ref("");
  const reportError = ref("");
  const cancelError = ref("");
  const cancelling = ref(false);
  let poller: { stop: () => void } | null = null;

  const stageText = computed(() => blindCheckStageText(progress, task.value?.status ?? ""));
  /** 已检查项占总项数的百分比；没有总数时为 0（进度条走活动状态，不按比例） */
  const progressPercent = computed(() =>
    progress.total > 0 ? Math.min(100, Math.round((progress.checkedCount / progress.total) * 100)) : 0,
  );

  function stopPolling(): void {
    if (poller) {
      poller.stop();
      poller = null;
    }
  }

  function disconnectAll(): void {
    stream.disconnect();
    stopPolling();
  }

  // ---- 终态 ----

  /** 完成：断流、拉报告。任务信息已经是最新的（接口刚给的）时不必再读一遍 */
  function finish(refresh = true): void {
    if (phase.value === "completed") return;
    phase.value = "completed";
    disconnectAll();
    if (refresh) void refreshTask();
    void loadReport();
  }

  function fail(message: string): void {
    phase.value = "failed";
    // 流上的 status=failed 不带文案（文案在前一条 error 事件里）；空着就从任务上读
    errorText.value = message;
    disconnectAll();
    void refreshTask();
  }

  function cancelled(reason: string, message: string): void {
    phase.value = "cancelled";
    cancelReason.value = reason;
    errorText.value = message || CANCEL_REASON_TEXT[reason] || "检查已取消";
    disconnectAll();
  }

  function notFound(): void {
    phase.value = "not_found";
    disconnectAll();
  }

  function applyTask(data: BlindCheckTask): void {
    task.value = data;
    if (data.status === "completed") {
      finish(false);
    } else if (data.status === "failed") {
      fail(data.error_message || "");
    } else if (data.status === "cancelled") {
      cancelled(data.cancel_reason ?? "", data.error_message ?? "");
    } else {
      phase.value = "running";
      progressSource.value = "stream";
      stream.connect(data.id);
    }
  }

  // ---- 读任务 / 拉报告 ----

  async function load(): Promise<void> {
    const expectedId = currentId();
    reset();
    // 没有任务 id（路由参数为空）就不发请求：/tasks/ 后面空着会打到别的接口上
    if (!expectedId) {
      notFound();
      return;
    }
    phase.value = "loading";
    try {
      const data = await getBlindCheckTask(expectedId);
      if (expectedId !== currentId()) return;
      applyTask(data);
    } catch (err) {
      if (expectedId !== currentId()) return;
      if (statusOf(err) === 404) {
        notFound();
        return;
      }
      loadError.value = apiErrorText(err) || "读取检查任务失败，请稍后重试";
      phase.value = "error";
    }
  }

  async function refreshTask(): Promise<void> {
    const expectedId = currentId();
    try {
      const data = await getBlindCheckTask(expectedId);
      if (expectedId !== currentId()) return;
      task.value = data;
    } catch {
      // 读不到就沿用手里已有的任务信息（文件名、方案名）
    }
  }

  async function loadReport(): Promise<void> {
    const expectedId = currentId();
    reportError.value = "";
    reportLoading.value = true;
    try {
      const data = await getBlindCheckReport(expectedId);
      if (expectedId !== currentId()) return;
      report.value = data;
    } catch (err) {
      if (expectedId !== currentId()) return;
      reportError.value = apiErrorText(err) || "报告加载失败，请稍后重试";
    } finally {
      if (expectedId === currentId()) reportLoading.value = false;
    }
  }

  // ---- 进度流上的事件 ----

  /** status（running）：按阶段刷新进度。已经判到一半时不被重连后重放的早期阶段带回去 */
  function applyProgress(event: BlindCheckStreamEvent): void {
    const stage = text(event.phase);
    if (!stage) return;
    if (progress.phase === "item_checked" && EARLIER_PHASES.has(stage)) return;
    progress.phase = stage;
    progress.paragraphCount = numOrNull(event.paragraph_count);
    progress.sectionCount = numOrNull(event.section_count);
    progress.bodyParagraphs = numOrNull(event.body_paragraphs);
    progress.headingParagraphs = numOrNull(event.heading_paragraphs);
    if (stage === "item_checked") {
      progress.checkedCount = num(event.checked_count);
      progress.total = num(event.total);
      progress.currentLabel = text(event.label);
      progress.currentItemStatus = text(event.item_status);
      progress.currentViolationCount = num(event.violation_count);
      progress.checkedChunks = null;
      progress.totalChunks = null;
    } else if (stage === "model_checking") {
      // 模型研判类检查项：块进度；已检查的项数保持上一次的值
      progress.checkedChunks = numOrNull(event.checked_chunks);
      progress.totalChunks = numOrNull(event.total_chunks);
    }
  }

  function handleEvent(event: BlindCheckStreamEvent): void {
    if (event.type === "result") {
      // result 在 status=completed 之前到：收到就算完成，后一条直接忽略
      finish();
      return;
    }
    if (event.type === "error") {
      // 服务端先发 error（带文案）再发 status=failed；文案先记下
      errorText.value = text(event.message) || "检查未能完成";
      return;
    }
    if (event.type !== "status") return;
    const status = text(event.status);
    if (status === "running") {
      applyProgress(event);
    } else if (status === "completed") {
      finish();
    } else if (status === "failed") {
      fail(errorText.value);
    } else if (status === "cancelled") {
      cancelled(text(event.cancel_reason), text(event.message));
    }
  }

  const stream = useBlindCheckStream({
    onEvent: handleEvent,
    // 任务已经不在进行中（终态 / 换了任务 / 读不到）就不再重连
    shouldStop: () => phase.value !== "running",
    onPermanentFailure: (_id, reason) => {
      if (phase.value !== "running") return;
      if (reason === "not_found") {
        notFound();
        return;
      }
      startPolling();
    },
  });

  // ---- 轮询降级 ----

  function startPolling(): void {
    if (phase.value !== "running" || poller) return;
    progressSource.value = "polling";
    poller = pollBlindCheckTaskUntilTerminal({
      taskId: currentId(),
      onTask: (data) => {
        task.value = data;
        if (isBlindCheckTerminal(data.status)) {
          stopPolling();
          applyTask(data);
        }
      },
      onError: (err) => {
        poller = null;
        if (statusOf(err) === 404) {
          notFound();
          return;
        }
        loadError.value = apiErrorText(err) || "读取检查进度失败，请稍后重试";
        phase.value = "error";
      },
    });
  }

  // ---- 取消检查（用户主动）----

  async function cancelCheck(): Promise<void> {
    if (phase.value !== "running" || cancelling.value) return;
    cancelling.value = true;
    cancelError.value = "";
    const expectedId = currentId();
    try {
      const data = await cancelBlindCheckTask(expectedId);
      if (expectedId !== currentId()) return;
      // 流上可能已经先一步收到 status=cancelled：那里落的是同一个终态，重复一次无害
      disconnectAll();
      applyTask(data);
    } catch (err) {
      if (expectedId !== currentId()) return;
      cancelError.value = apiErrorText(err) || "取消检查失败，请稍后重试";
    } finally {
      if (expectedId === currentId()) cancelling.value = false;
    }
  }

  /** 清空全部状态并断开连接（切换任务 / 重新加载） */
  function reset(): void {
    disconnectAll();
    task.value = null;
    report.value = null;
    reportLoading.value = false;
    reportError.value = "";
    errorText.value = "";
    cancelReason.value = "";
    loadError.value = "";
    cancelError.value = "";
    cancelling.value = false;
    progressSource.value = "stream";
    Object.assign(progress, emptyProgress());
  }

  // 任务 id 变了（同一路由组件里换任务）：旧连接在 reset 里断掉，再读新任务
  watch(id, () => {
    void load();
  });
  onMounted(() => {
    void load();
  });
  onBeforeUnmount(() => {
    disconnectAll();
  });

  return {
    task,
    phase,
    progress,
    progressSource,
    stageText,
    progressPercent,
    report,
    reportLoading,
    /** 失败 / 取消的原因（服务端给的文案；空时看 task.error_message） */
    errorText,
    cancelReason,
    loadError,
    reportError,
    cancelError,
    cancelling,
    /** 从头再来：读任务 → 接进度流（或直接出报告） */
    reload: load,
    /** 只重拉报告 */
    loadReport,
    cancelCheck,
  };
}
