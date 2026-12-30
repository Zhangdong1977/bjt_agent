<script setup lang="ts">
/**
 * 插件面板里的暗标检查（方案化流程，任务 23）。不挂站内布局，显示在 Word / WPS 的任务窗格里。
 *
 * 第一步「检查方案」：与 web 端 views/BlindCheckSchemeView.vue 同一套装配——三种来源（粘贴要求 /
 * 上传要求文档 / 官方方案）汇到同一个检查项编辑器（CheckItemEditor），外加方案名称。
 *
 * 第二步「检查当前文档」：不选文件，点「导出并检查当前文档」让插件把当前文档（含未保存修改）导出成
 * .docx 副本并上传（任务 22 的 useBlindCheckDocumentExport），拿到待检文档 id 后发起检查，``channel``
 * 传 ``plugin``；之后在本页看进度和报告（任务 08 的 BlindCheckReport，插件模式：按文档位置组织的问题树，
 * 点一条问题让 Word 跳到那一处——只选中、不在文档上加标注；2026-12-24 起）。
 * 检查在本机不做，走服务端检查引擎——插件端不再写一套检查（49 号文档 §4.5）。
 *
 * 「检查的是导出时刻的副本」：发起后记下导出时的文档事实（document_key + snapshot_id），之后定时请插件
 * 重发文档上下文比对；文档被切换或正文改了就在报告顶部提示重新发起。插件只对正文文本做指纹，只改格式
 * （字体、行距这类暗标检查最在意的）不会改变 snapshot_id，所以固定的说明常驻、提示只是加一层保险。
 *
 * 顶部账户条（2026-12-28，与标书生成页 / 旧流程暗标检查页同一套）：logo + 积分、豆两个胶囊 + 「充值」入口；
 * 进页面读一次钱包，检查结束后再刷新（用量在任务收尾时才结算）；发起时 402 余额不足弹「去充值」提示框。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { Modal, message } from "ant-design-vue";
import CheckItemEditor from "@/components/blind-check/CheckItemEditor.vue";
import OfficialSchemePicker from "@/components/blind-check/OfficialSchemePicker.vue";
import RequirementDocUpload from "@/components/blind-check/RequirementDocUpload.vue";
import RequirementPasteBox from "@/components/blind-check/RequirementPasteBox.vue";
import BlindCheckReport from "@/components/blind-check/BlindCheckReport.vue";
import {
  BlindDocumentUploadError,
  useBlindCheckDocumentExport,
} from "@/composables/useBlindCheckDocumentExport";
import { useVstoBridge } from "@/composables/useVstoBridge";
import { SCHEME_FREE_SUPPORT_MODES, startSchemeBlindCheckTask } from "@/api/blindCheck";
import type { BlindCheckDocument, BlindCheckTask } from "@/api/blindCheck";
import { getBlindCheckSchemeCatalog } from "@/api/blindCheckScheme";
import type { CheckItemInput, SchemeSourceKind, SupportMode } from "@/api/blindCheckScheme";
import type { SchemeDocumentParseResponse, SchemeParseResponse, UnparsedSentence } from "@/api/blindCheckScheme";
import type { TreeProblem } from "@/components/blind-check/problemTree";
import type { SchemeLocateTarget } from "@/composables/useVstoBridge";
import { apiErrorText } from "@/utils/apiError";
import { useBillingStore } from "@/stores/billing";
import RechargeEntry from "@/components/billing/RechargeEntry.vue";
import { notifyInsufficientBalance } from "@/components/billing/recharge";
import logoUrl from "@/assets/images/ui/common-logo-black.png";
import iconWallet from "@/assets/images/ui/metric-icon-wallet.png";
import iconPoints from "@/assets/images/ui/metric-icon-points.png";

const READY_TYPE = "bjt.vsto.ready";

// ---------------------------------------------------------------------------
// 第一步：检查方案（装配与 web 端一致）
// ---------------------------------------------------------------------------

/** 确认过的检查项（只带 raw，不带机器值） */
const items = ref<CheckItemInput[]>([]);
/** 方案名称：粘贴 / 上传默认留空（发起时用导出副本的文件名），官方方案默认用方案标题；用户可以改 */
const schemeName = ref("");
const sourceKind = ref<SchemeSourceKind>("paste");
const officialSchemeId = ref<string | null>(null);
/** 粘贴 / 上传要求：用户确认时所依据的要求原文 */
const requirementText = ref<string | null>(null);
/** 编辑器里有检查项、但还没通过校验（校验中或有无法识别的要求） */
const editorValid = ref(false);
const editorBusy = computed(() => items.value.length > 0 && !editorValid.value);
const nameTouched = ref(false);
const unparsed = ref<UnparsedSentence[]>([]);
const notes = ref<string[]>([]);
/** 两个来源组件各自的要求原文（留在页面里，切换来源不丢） */
const pasteText = ref("");
const uploadText = ref("");

const SOURCE_TABS: { key: SchemeSourceKind; label: string }[] = [
  { key: "paste", label: "粘贴要求" },
  { key: "upload", label: "上传要求文档" },
  { key: "official", label: "官方方案" },
];

function sourceLabel(kind: SchemeSourceKind): string {
  return SOURCE_TABS.find((tab) => tab.key === kind)?.label ?? kind;
}

/** 用户改了方案名称：之后换一批检查项也不覆盖它 */
function onNameInput(): void {
  nameTouched.value = true;
}

/** 清掉一个来源留下的全部产出 */
function clearScheme(): void {
  items.value = [];
  unparsed.value = [];
  notes.value = [];
  schemeName.value = "";
  officialSchemeId.value = null;
  requirementText.value = null;
  nameTouched.value = false;
}

function switchSource(target: SchemeSourceKind): void {
  if (target === sourceKind.value) return;
  if (!items.value.length) {
    sourceKind.value = target;
    clearScheme();
    return;
  }
  Modal.confirm({
    title: "切换来源会清空现有的检查项",
    content: `检查项列表里已有 ${items.value.length} 个检查项，切换到「${sourceLabel(target)}」后会先清空它们。要切换吗？`,
    okText: "切换并清空",
    cancelText: "留在这里",
    onOk: () => {
      sourceKind.value = target;
      clearScheme();
    },
  });
}

/** 一批检查项 → 提交形态（只留约定里的字段）。解析结果是完整形态 CheckItem，官方方案给的是提交形态，都能进 */
function toInputs(result: { items: CheckItemInput[] }): CheckItemInput[] {
  return result.items.map((item) => ({
    group_key: item.group_key,
    item_key: item.item_key,
    raw: item.raw ?? null,
    note: item.note ?? null,
    enabled: item.enabled ?? true,
    source: item.source,
  }));
}

/**
 * 一批检查项进编辑器。列表里已经有检查项（手动添加过、上一批之后改过）时先确认再替换。
 * meta 是这一批的「附件」：要求原文（粘贴 / 上传）与方案名、官方方案 id（官方方案）
 */
function replaceItems(
  result: { items: CheckItemInput[]; unparsed: UnparsedSentence[]; notes?: string[] },
  meta: { text: string | null; schemeName?: string; schemeId?: string | null },
  describe: { title: string; count: string },
): void {
  const commit = () => {
    items.value = toInputs(result);
    unparsed.value = result.unparsed;
    notes.value = result.notes ?? [];
    requirementText.value = meta.text;
    officialSchemeId.value = meta.schemeId ?? null;
    // 用户没改过方案名称时才换成这一批的默认名
    if (!nameTouched.value) schemeName.value = meta.schemeName ?? "";
  };
  if (!items.value.length) {
    commit();
    return;
  }
  Modal.confirm({
    title: `用${describe.title}替换现有的检查项？`,
    content: `${describe.count}，会替换列表里现有的 ${items.value.length} 个（包括改过的内容）。`,
    okText: "替换",
    cancelText: "保留现有检查项",
    onOk: commit,
    onCancel: () => message.info("已保留现有的检查项"),
  });
}

function parsedDescribe(result: { items: unknown[] }): { title: string; count: string } {
  return { title: "新解析出的检查项", count: `这次解析出 ${result.items.length} 个检查项` };
}

function onPasteParsed(result: SchemeParseResponse): void {
  replaceItems(result, { text: pasteText.value.trim() || null }, parsedDescribe(result));
}

function onUploadParsed(result: SchemeDocumentParseResponse): void {
  replaceItems(result, { text: result.requirement_text || null }, parsedDescribe(result));
}

function onOfficialSelected(payload: { items: CheckItemInput[]; schemeName: string; schemeId: string }): void {
  replaceItems(
    { items: payload.items, unparsed: [], notes: [] },
    { text: null, schemeName: payload.schemeName, schemeId: payload.schemeId },
    { title: "这个方案的检查项", count: `这个方案有 ${payload.items.length} 个检查项` },
  );
}

function onOfficialCancel(): void {
  sourceKind.value = "paste";
  clearScheme();
}

// ---------------------------------------------------------------------------
// 第二步：检查当前文档（导出副本 → 上传 → 发起）
// ---------------------------------------------------------------------------

const bridge = useVstoBridge();
const exporter = useBlindCheckDocumentExport();

const stage = ref<"scheme" | "report">("scheme");
const taskId = ref("");
/** 从点「导出并检查」到拿到待检文档这一段（含导出前刷新文档事实） */
const exportBusy = ref(false);
const startBusy = ref(false);
const errorMsg = ref("");
/** 错误码对应的处置说明，接在错误文案后面 */
const errorHint = ref("");
/** 取消这类不算错误的提示 */
const noticeText = ref("");

/** 发起后用来比对「文档在导出后有没有变」的文档事实：都取自插件的文档上下文 */
interface DocumentFacts {
  /** 文档身份（路径的哈希）：变了说明 Word 里换了另一份文档 */
  documentKey: string;
  documentName: string;
  /** 正文内容的指纹标识：正文改了才会变，只改格式不变 */
  snapshotId: string;
  /** 修订串（最后保存时间 | 是否已保存 | 结束位置 | 段数 | 正文哈希），只给人看 */
  revision: string;
}

interface ExportedDocument {
  document: BlindCheckDocument;
  fileName: string;
  fileSize: number;
  fidelityExact: boolean;
  /** 导出时刻的文档事实；上下文没拿到时为 null（此时无法比对） */
  facts: DocumentFacts | null;
}

const exported = ref<ExportedDocument | null>(null);

function currentFacts(): DocumentFacts | null {
  const context = bridge.documentContext.value;
  if (!context) return null;
  return {
    documentKey: context.document_key,
    documentName: context.document_name,
    snapshotId: context.snapshot_id,
    revision: context.document_revision,
  };
}

/** 导出前请插件重发一次文档上下文（发 ready），等它回来或超时：true = 拿到了新的上下文。
 *  不刷新的话，页面打开之后用户改过文档，「导出时刻」就会记成打开页面时的旧状态。 */
function refreshFacts(waitMs: number): Promise<boolean> {
  return new Promise((resolve) => {
    let unwatch = () => {};
    const stop = () => {
      clearTimeout(timer);
      unwatch();
    };
    const timer = setTimeout(() => {
      stop();
      resolve(false);
    }, waitMs);
    unwatch = watch(
      bridge.documentContext,
      () => {
        stop();
        resolve(true);
      },
      { flush: "sync" },
    );
    bridge.postBridge({ type: READY_TYPE });
  });
}

// ---- 本次检查免不免费（任务 35）：与 web 端 DocumentUploadStart 同一判据，依据只能是服务端给的目录支持方式 ----
const enabledCount = computed(() => items.value.filter((item) => item.enabled !== false).length);
const supportModes = ref<Map<string, SupportMode> | null>(null);
let catalogModesRequest: Promise<Map<string, SupportMode>> | null = null;
let disposed = false;

function fetchSupportModes(): Promise<Map<string, SupportMode>> {
  if (!catalogModesRequest) {
    catalogModesRequest = getBlindCheckSchemeCatalog()
      .then((response) => {
        const modes = new Map<string, SupportMode>();
        for (const group of response.groups) {
          for (const item of group.items) modes.set(`${group.key}:${item.item_key}`, item.support_mode);
        }
        return modes;
      })
      .catch((error: unknown) => {
        catalogModesRequest = null;
        throw error;
      });
  }
  return catalogModesRequest;
}

fetchSupportModes()
  .then((modes) => {
    if (!disposed) supportModes.value = modes;
  })
  .catch(() => {
    // 目录取不到：不预判为免费；发起时以服务端的预检与响应里的 billing 为准
  });

/** free / paid；目录没取到、没有启用的项时为 null（不显示计费提示） */
const billingMode = computed<"free" | "paid" | null>(() => {
  const modes = supportModes.value;
  if (!modes || enabledCount.value === 0) return null;
  const free = items.value
    .filter((item) => item.enabled !== false)
    .every((item) => {
      const mode = modes.get(`${item.group_key}:${item.item_key}`);
      return mode !== undefined && SCHEME_FREE_SUPPORT_MODES.includes(mode);
    });
  return free ? "free" : "paid";
});

const billingHint = computed(() => {
  if (billingMode.value === "free") return "本次检查免费";
  if (billingMode.value === "paid") return "含需要 AI 研判的检查项，按用量计费";
  return "开始时预检余额并计费";
});

/** 进了本页却发现插件不支持导出（正常不会发生：分流入口已经把旧插件送去旧流程） */
const pluginUnsupported = computed(() => exporter.capabilityKnown.value && !exporter.supported.value);

/** 「导出并检查当前文档」不可点的原因；空串 = 可以 */
const blockedReason = computed(() => {
  if (!bridge.available.value) return "没有连上 Word 插件，请从 Word / WPS 的任务面板里打开本页";
  if (!bridge.contextReady.value) return "正在读取 Word 里的当前文档…";
  if (pluginUnsupported.value) return "当前 Word 插件版本不支持导出文档";
  if (editorBusy.value) return "检查项还没通过校验，请先处理编辑器里的提示";
  if (enabledCount.value === 0) return "至少启用一个检查项才能发起检查";
  return "";
});

const documentName = computed(() => bridge.documentContext.value?.document_name || "");

/** 报告顶部「文档变了」的说明；没变化时为空串 */
const modifiedText = computed(() => {
  if (modified.value === "changed") return "检查的是导出时刻的副本，文档在导出后有修改，如需检查最新内容请重新发起。";
  if (modified.value === "switched") {
    return `Word 里当前打开的文档已切换，这份报告对应的是导出时刻的副本（${exported.value?.facts?.documentName || exported.value?.fileName || ""}）。如需检查当前文档，请重新发起。`;
  }
  return "";
});

const exportPercent = computed(() => {
  const current = exporter.progress.value;
  if (!current || current.total <= 0) return 0;
  return Math.min(100, Math.round((current.sent / current.total) * 100));
});

/** 导出 / 上传到哪一段了 */
const progressText = computed(() => {
  const current = exporter.progress.value;
  if (!current) return "正在等待 Word 插件响应…";
  if (current.phase === "export") return "正在导出文档副本…（文档较大时可能需要一两分钟，期间没有进度是正常的）";
  return current.total > 0
    ? `正在上传文档副本 ${exportPercent.value}%`
    : "正在上传文档副本…";
});

function formatBytes(value: number): string {
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${(value / 1024 / 1024).toFixed(1)} M`;
}

/** 插件错误码 → 接下来怎么办。插件自己的文案已经说明出了什么事，这里只补处置建议 */
const CODE_HINTS: Record<string, string> = {
  no_document: "请先在 Word / WPS 里打开要检查的文档，再点「导出并检查当前文档」。",
  document_switched: "请切回要检查的文档后重新发起。",
  unsupported_format:
    "当前文档不是 .docx 格式（例如 .doc 旧版格式），无法导出副本。请用 Word「另存为」存成 .docx 后再检查。",
  encrypted: "当前文档设有打开密码，无法导出副本。请先取消密码保护（另存为不加密的 .docx）后再检查。",
  too_large: "文档超过大小上限。请精简文档后重试，或在网页端上传 .docx 文件检查。",
  busy: "Word 插件正在处理上一个请求，请稍后再试。",
  invalid_request: "请关闭本页后从插件重新打开。",
  unauthorized: "登录已过期，请在插件里重新登录后再试。",
  forbidden: "当前账号没有上传文档的权限。",
  no_token: "请在插件里重新登录后再试。",
};

function showExportError(err: unknown): void {
  if (err instanceof BlindDocumentUploadError) {
    if (err.kind === "cancelled") {
      noticeText.value = "已取消导出，没有发起检查，也不扣积分。";
      return;
    }
    errorMsg.value = err.message;
    errorHint.value = err.code ? CODE_HINTS[err.code] ?? "" : "";
    return;
  }
  errorMsg.value = err instanceof Error ? err.message : "导出文档失败，请重试";
  errorHint.value = "";
}

/** 刷新文档事实最多等多久：拿不到就用页面上已有的上下文（顶多比对不准，不影响导出） */
const FACTS_WAIT_MS = 3_000;

/** 导出并检查当前文档：导出副本 → 上传 → 发起。任何一步失败都留在第二步，说明原因。 */
async function exportAndCheck(): Promise<void> {
  if (blockedReason.value || exportBusy.value || startBusy.value) return;
  exportBusy.value = true;
  errorMsg.value = "";
  errorHint.value = "";
  noticeText.value = "";
  exported.value = null;
  try {
    await refreshFacts(FACTS_WAIT_MS);
    const facts = currentFacts();
    const result = await exporter.exportAndUpload({ documentKey: facts?.documentKey ?? null });
    exported.value = {
      document: result.document,
      fileName: result.fileName || result.document.original_filename,
      fileSize: result.fileSize,
      fidelityExact: result.fidelityExact,
      facts,
    };
    await startCheck();
  } catch (err) {
    showExportError(err);
  } finally {
    exportBusy.value = false;
  }
}

function cancelExport(): void {
  exporter.cancel();
}

/** 重新导出：丢掉已上传的副本（比如改了文档之后） */
function discardExported(): void {
  exported.value = null;
  errorMsg.value = "";
  errorHint.value = "";
}

function schemeTitle(): string {
  const trimmed = schemeName.value.trim();
  if (trimmed) return trimmed;
  const current = exported.value;
  const filename = current ? current.fileName || current.document.original_filename : "";
  return filename.replace(/\.[^.]+$/, "") || "暗标检查方案";
}

/** 只整理约定里的字段再发（与 web 端同一套）；机器值由服务端按 raw 算 */
function toRequestItems(): CheckItemInput[] {
  return items.value.map((item) => ({
    ...item,
    raw: item.raw ?? null,
    enabled: item.enabled ?? true,
    source: {
      ...item.source,
      scheme_id: item.source.scheme_id ?? null,
      quote: item.source.quote ?? null,
      where: item.source.where ?? null,
    },
  }));
}

/** 用已上传的副本发起检查。失败（402 余额不足 / 409 已有进行中的检查 / 422 要求无法识别）时副本留着，
 *  用户处理后可以直接再点「开始检查」，不用重新导出。 */
async function startCheck(): Promise<void> {
  const current = exported.value;
  if (!current || startBusy.value) return;
  startBusy.value = true;
  errorMsg.value = "";
  errorHint.value = "";
  noticeText.value = "";
  try {
    const task: BlindCheckTask = await startSchemeBlindCheckTask({
      document_id: current.document.id,
      name: schemeTitle(),
      source_kind: sourceKind.value,
      official_scheme_id: officialSchemeId.value ?? null,
      requirement_text: requirementText.value ?? null,
      items: toRequestItems(),
      // 插件面板发起：任务来源记 plugin（执行侧与 web 任务一样走服务端检查引擎）
      channel: "plugin",
    });
    taskId.value = task.id;
    stage.value = "report";
  } catch (err) {
    // 402 余额不足（只对含 AI 研判项的付费方案）：弹「积分余额不足」提示框，一键去充值；其余错误照旧留在页内
    if (!notifyInsufficientBalance(err, "积分余额不足，无法发起暗标检查。")) {
      errorMsg.value = apiErrorText(err) || "发起检查失败，请稍后重试";
    }
  } finally {
    startBusy.value = false;
  }
}

// ---------------------------------------------------------------------------
// 顶部账户条：积分、豆、充值入口
// ---------------------------------------------------------------------------

const billingStore = useBillingStore();

function formatMetric(value: number) {
  return new Intl.NumberFormat("zh-CN").format(Math.round(value || 0));
}

/** 余额条只读展示：静默刷新，失败不打断检查（与标书生成页同口径） */
function refreshWallet() {
  void billingStore.fetchWallet().catch(() => undefined);
}

/** 任务到终态后再等多久兜底刷新一次余额：服务端是先把任务标成完成、再在收尾里结算用量，
 *  刚收到「完成」那一刻结算可能还没落地 */
const SETTLE_REFRESH_DELAY_MS = 2_000;
let settleTimer: ReturnType<typeof setTimeout> | null = null;

/** 检查结束（完成 / 失败 / 取消）：先刷一次，稍后再兜底刷一次，余额条跟上结算后的数 */
function refreshWalletAfterSettle() {
  refreshWallet();
  if (settleTimer) clearTimeout(settleTimer);
  settleTimer = setTimeout(refreshWallet, SETTLE_REFRESH_DELAY_MS);
}

// ---------------------------------------------------------------------------
// 报告阶段：文档在导出后有没有变
// ---------------------------------------------------------------------------

/** none = 没发现变化；changed = 正文改了；switched = Word 里换成了另一份文档 */
type ModifiedState = "none" | "changed" | "switched";
const modified = ref<ModifiedState>("none");
/** 每隔多久请插件重发一次文档上下文来比对；最多盯多久（检查早已结束之后就不再打扰 Word） */
const WATCH_INTERVAL_MS = 10_000;
const WATCH_MAX_MS = 60 * 60_000;
let watchTimer: ReturnType<typeof setInterval> | null = null;
let watchElapsed = 0;

function stopWatch(): void {
  if (watchTimer) clearInterval(watchTimer);
  watchTimer = null;
}

/** 拿最新的文档上下文与导出时刻的事实比对。拿不到事实（导出前没读到上下文）就比不了，只留固定说明 */
function compareFacts(): void {
  if (stage.value !== "report" || modified.value !== "none") return;
  const facts = exported.value?.facts;
  const context = bridge.documentContext.value;
  if (!facts || !facts.snapshotId || !context || !context.snapshot_id) return;
  if (context.document_key !== facts.documentKey) modified.value = "switched";
  else if (context.snapshot_id !== facts.snapshotId) modified.value = "changed";
  if (modified.value !== "none") stopWatch();
}

watch(bridge.documentContext, compareFacts);

/** 问题树点了一条问题（2026-12-24）：让 Word 跳过去。文字取自批注文档的锚点表（服务端按违规区间切出来的那几个字，
 *  锚点表还没到时退回记录的原文摘录，只够确认是哪一段）；返回一句跳不了的原因，跳成了返回空串。 */
async function locateProblem(problem: TreeProblem): Promise<string> {
  if (!bridge.available.value) return "只能在 Word 插件的任务面板里跳转";
  const violation = problem.violation;
  const anchor = problem.anchor;
  const part = /^(header|footer)-/.exec(violation.story || "")?.[1];
  const storyKind = part === "header" || part === "footer" ? part : undefined;
  const kind: SchemeLocateTarget["kind"] =
    anchor?.kind
    ?? storyKind
    ?? (violation.paragraph_index === null && violation.section_index !== null ? "section" : "paragraph");
  // 文字类（违规文字 / 页眉页脚里的文字）：把要选中的那几个字拿去 Word 里找（锚点表给的，上限 120 字）；
  // 整段 / 整节一类只按段号、节号跳，文字只用来确认找的是不是那一段（取开头 40 字）
  const located = anchor?.spans.map((span) => span.text || "").join("") || violation.excerpt || "";
  const textual = kind === "text" || kind === "header" || kind === "footer";
  const query = textual ? excerptHead(located, 120) : excerptHead(located);
  try {
    const result = await bridge.locateScheme(
      {
        kind,
        story: violation.story || anchor?.story || "main",
        paragraph_index: violation.paragraph_index ?? anchor?.anchor_paragraph ?? null,
        section_index: violation.section_index ?? anchor?.section_index ?? null,
        query,
      },
      exported.value?.facts?.documentKey ?? null,
    );
    if (result.success) return "";
    return result.error || "Word 里没能跳到这一处，请确认插件已更新到最新版本";
  } catch (err) {
    return err instanceof Error ? err.message : "Word 里没能跳到这一处";
  }
}

/** 压掉换行、制表符，截到 `max` 个字 */
function excerptHead(text: string | null | undefined, max = 40): string {
  return (text || "").replace(/\s+/g, " ").trim().slice(0, max);
}

function tickWatch(): void {
  if (stage.value !== "report" || watchTimer === null) return;
  // 面板被遮住时不去读 Word（插件读上下文要在 Word 主线程上算正文哈希），露出来时再比对
  if (document.hidden) return;
  watchElapsed += WATCH_INTERVAL_MS;
  if (watchElapsed >= WATCH_MAX_MS) {
    stopWatch();
    return;
  }
  bridge.postBridge({ type: READY_TYPE });
}

watch(stage, (next) => {
  if (next === "report") {
    modified.value = "none";
    watchElapsed = 0;
    stopWatch();
    watchTimer = setInterval(tickWatch, WATCH_INTERVAL_MS);
    return;
  }
  stopWatch();
});

/** 回到第一步：改方案或重新导出。已上传的副本一并丢掉——下次一定重新导出当前文档 */
function backToScheme(): void {
  stopWatch();
  stage.value = "scheme";
  taskId.value = "";
  exported.value = null;
  modified.value = "none";
  errorMsg.value = "";
  errorHint.value = "";
  noticeText.value = "";
}

onMounted(() => {
  refreshWallet();
  document.addEventListener("visibilitychange", tickWatch);
});

onBeforeUnmount(() => {
  disposed = true;
  document.removeEventListener("visibilitychange", tickWatch);
  stopWatch();
  if (settleTimer) clearTimeout(settleTimer);
  settleTimer = null;
});
</script>

<template>
  <div class="blind-check-plugin">
    <!-- 顶部账户条：与标书生成页 / 旧流程暗标检查页同一套（logo + 积分、豆 + 充值），两个阶段都常驻 -->
    <div class="top-bar">
      <div class="brand-line" />
      <header class="panel-header">
        <img :src="logoUrl" alt="标书审查智能体" class="panel-logo">
        <div class="account-strip" aria-label="账户余额">
          <span class="metric-pill" :style="{ '--pill-icon': `url(${iconWallet})` }">
            <span>{{ billingStore.loading && !billingStore.wallet ? "--" : formatMetric(billingStore.balanceWen) }}积分</span>
          </span>
          <span class="metric-pill" :style="{ '--pill-icon': `url(${iconPoints})` }">
            <span>{{ billingStore.loading && !billingStore.wallet ? "--" : formatMetric(billingStore.points) }}豆</span>
          </span>
          <RechargeEntry />
        </div>
      </header>
    </div>

    <template v-if="stage === 'scheme'">
      <header class="page-head">
        <div class="page-head-text">
          <h1 class="page-title">暗标检查</h1>
          <p class="page-sub">
            确认检查方案 → 导出当前文档 → 开始检查。确认方案与导出文档不扣积分；检查项都不需要 AI
            研判时，本次检查免费；含需要 AI 研判的检查项时按用量计费。
          </p>
        </div>
      </header>

      <!-- 第一步：三种来源汇到下面同一个检查项编辑器（与 web 端同一套装配） -->
      <section class="step">
        <h2 class="step-title">第一步 · 检查方案</h2>
        <div class="source-tabs" role="tablist" aria-label="检查方案的来源">
          <button
            v-for="tab in SOURCE_TABS"
            :key="tab.key"
            type="button"
            role="tab"
            class="source-tab"
            :class="{ 'is-active': sourceKind === tab.key }"
            :aria-selected="sourceKind === tab.key"
            @click="switchSource(tab.key)"
          >
            {{ tab.label }}
          </button>
        </div>

        <div class="source-panel">
          <RequirementPasteBox
            v-if="sourceKind === 'paste'"
            v-model="pasteText"
            @parsed="onPasteParsed"
          />
          <RequirementDocUpload
            v-else-if="sourceKind === 'upload'"
            v-model="uploadText"
            @parsed="onUploadParsed"
          />
          <OfficialSchemePicker v-else @selected="onOfficialSelected" @cancel="onOfficialCancel" />
        </div>

        <CheckItemEditor
          v-model="items"
          v-model:valid="editorValid"
          :source-kind="sourceKind"
          :unparsed="unparsed"
          :notes="notes"
        />

        <div class="scheme-name-row">
          <label class="scheme-name-label" for="blind-check-plugin-scheme-name">方案名称</label>
          <a-input
            id="blind-check-plugin-scheme-name"
            v-model:value="schemeName"
            class="scheme-name-input"
            :maxlength="200"
            placeholder="给这套方案起个名字（不填则用当前文档的文件名）"
            @update:value="onNameInput"
          />
        </div>
      </section>

      <!-- 第二步：让插件导出当前文档并上传，然后发起 -->
      <section class="step export-step">
        <h2 class="step-title">第二步 · 检查当前文档</h2>
        <div class="doc-state">
          <span class="doc-state-label">Word 中的当前文档</span>
          <span class="doc-state-name" :title="documentName">{{ documentName || "尚未读取到" }}</span>
        </div>

        <div v-if="pluginUnsupported" class="upgrade-notice" role="alert">
          当前 Word 插件版本不支持导出文档，无法在这里检查。请升级插件后再试；也可以在网页端直接上传
          .docx 文件检查。
        </div>

        <template v-else>
          <!-- 导出 / 上传中：阶段 + 进度 + 取消 -->
          <div v-if="exporter.exporting.value" class="export-progress" role="status" aria-live="polite">
            <div class="export-progress-row">
              <span>{{ progressText }}</span>
              <a-button size="small" @click="cancelExport">取消</a-button>
            </div>
            <a-progress
              v-if="exporter.progress.value && exporter.progress.value.phase === 'upload' && exporter.progress.value.total > 0"
              :percent="exportPercent"
              status="active"
              :show-info="false"
              :stroke-width="6"
            />
          </div>

          <!-- 已导出并上传：发起失败时留在这里，可以直接再发起或重新导出 -->
          <div v-else-if="exported" class="document-info">
            <div class="doc-header">
              <p class="filename">{{ exported.fileName }}</p>
              <span class="doc-status">已导出并上传</span>
              <span v-if="exported.fileSize > 0" class="doc-size">{{ formatBytes(exported.fileSize) }}</span>
            </div>
            <p v-if="!exported.fidelityExact" class="fidelity-note">
              副本经兼容方式导出，样式与文档属性可能与原件有差异，结果仅供参考。
            </p>
            <div class="doc-actions">
              <a-button type="primary" :loading="startBusy" :disabled="editorBusy" @click="startCheck">开始检查</a-button>
              <a-button :disabled="startBusy" @click="discardExported">重新导出</a-button>
            </div>
          </div>

          <div v-else class="start-row">
            <a-button
              type="primary"
              :loading="exportBusy || startBusy"
              :disabled="!!blockedReason || editorBusy"
              @click="exportAndCheck"
            >
              导出并检查当前文档
            </a-button>
            <span v-if="billingMode === 'free'" class="billing-tag">本次检查免费</span>
            <span class="start-hint">
              <template v-if="blockedReason">{{ blockedReason }}</template>
              <template v-else>按 {{ enabledCount }} 个启用的检查项检查；{{ billingHint }}</template>
            </span>
          </div>
        </template>

        <a-alert
          v-if="errorMsg"
          class="step-error"
          type="error"
          show-icon
          :message="errorMsg"
          :description="errorHint || undefined"
        />
        <p v-else-if="noticeText" class="step-notice" role="status">{{ noticeText }}</p>

        <p class="step-note">
          检查的是导出时刻的文档副本：导出之后对文档的修改不在本次检查范围内，改完后需要重新发起。
        </p>
      </section>
    </template>

    <template v-else>
      <div class="report-bar">
        <div class="report-bar-head">
          <h1 class="page-title">暗标检查报告</h1>
          <a-button size="small" @click="backToScheme">返回修改方案</a-button>
        </div>
        <a-alert v-if="modified !== 'none'" class="copy-alert" type="warning" show-icon :message="modifiedText">
          <template #action>
            <a-button size="small" type="primary" @click="backToScheme">重新检查最新文档</a-button>
          </template>
        </a-alert>
        <p v-else class="copy-note">
          检查的是导出时刻的副本（{{ exported ? exported.fileName : "" }}）。导出后对文档的修改不在本次检查范围内；需要检查最新内容时，请重新发起。
        </p>
        <p v-if="exported && !exported.fidelityExact" class="copy-note">
          副本经兼容方式导出，样式与文档属性可能与原件有差异，结果仅供参考。
        </p>
      </div>
      <!-- 报告（任务 08；2026-12-24 起是按文档位置组织的问题树）：点一条问题让 Word 跳过去，插件里不放预览、不加标注 -->
      <BlindCheckReport :task-id="taskId" :show-back="false" mode="plugin" :locate="locateProblem" @finished="refreshWalletAfterSettle" />
    </template>
  </div>
</template>

<style scoped>
.blind-check-plugin {
  display: flex;
  flex-direction: column;
  gap: 16px;
  min-width: 0;
  padding: 16px 20px;
  background: #fff;
}

/* ---- 顶部账户条：尺寸、配色与 BidWizardView / BlindCheckView 的同名类一致（胶囊高 29px、圆角 999px，充值按钮同高）---- */
.top-bar {
  /* 顶到页面边缘：抵消外层的内边距，品牌线才贴着面板顶边 */
  margin: -16px -20px 0;
}

.brand-line {
  height: 3px;
  background: linear-gradient(90deg, #d7041a, #b80015);
}

.panel-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-width: 0;
  min-height: 60px;
  padding: 10px 20px;
}

.panel-logo {
  width: 108px;
  height: auto;
  object-fit: contain;
}

.account-strip {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.metric-pill {
  display: inline-flex;
  align-items: center;
  box-sizing: border-box;
  height: 29px;
  min-width: 88px;
  padding: 0 11px 0 9px;
  border-radius: 999px;
  background: linear-gradient(180deg, #fafafa 0%, #fbe3be 9%, #fbe1ba 50%, #fbe3be 91%, #fafafa 100%);
  color: #333;
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;
}

.metric-pill::before {
  content: "";
  flex: 0 0 17px;
  width: 17px;
  height: 20px;
  margin-right: 5px;
  background: var(--pill-icon) center / contain no-repeat;
}

.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  min-width: 0;
}

/* 标题与副标题必须包在这一层里：直接当 flex 子项时，副标题会把标题挤成一列竖排的字 */
.page-head-text {
  min-width: 0;
}

.page-title {
  margin: 0;
  font-size: 18px;
  font-weight: 700;
  color: #222;
}

.page-sub {
  margin: 6px 0 0;
  font-size: 13px;
  line-height: 1.6;
  color: #888;
}

.step-title {
  margin: 0 0 12px;
  font-size: 15px;
  font-weight: 600;
  color: #222;
}

.step {
  display: flex;
  flex-direction: column;
  gap: 14px;
  min-width: 0;
  padding: 14px;
  border: 1px solid #e0e0e0;
  border-radius: 12px;
  background: #fff;
}

.source-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.source-tab {
  padding: 5px 14px;
  border: 1px solid #d9d9d9;
  border-radius: 999px;
  background: #fff;
  color: #555;
  font: inherit;
  font-size: 13px;
  cursor: pointer;
  white-space: nowrap;
}

.source-tab:hover {
  color: #d7041a;
  border-color: #d7041a;
}

.source-tab.is-active {
  color: #fff;
  background: #d7041a;
  border-color: #d7041a;
}

.source-panel {
  min-width: 0;
}

.scheme-name-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 12px;
  min-width: 0;
}

.scheme-name-label {
  flex-shrink: 0;
  font-size: 13px;
  color: #555;
}

.scheme-name-input {
  flex: 1 1 14rem;
  min-width: 0;
}

/* ---- 第二步：当前文档 ---- */
.doc-state {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 10px;
  min-width: 0;
  padding: 8px 12px;
  border-radius: 8px;
  background: #fafafa;
  font-size: 13px;
}

.doc-state-label {
  flex-shrink: 0;
  color: #888;
}

.doc-state-name {
  min-width: 0;
  font-weight: 500;
  color: #222;
  overflow-wrap: anywhere;
}

.upgrade-notice {
  padding: 10px 12px;
  border: 1px solid #ffe58f;
  border-radius: 8px;
  background: #fffbe6;
  color: #614700;
  font-size: 13px;
  line-height: 1.6;
}

.export-progress {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}

.export-progress-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px 12px;
  font-size: 13px;
  color: #555;
}

.export-progress-row > span {
  flex: 1 1 12rem;
  min-width: 0;
}

.document-info {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
  padding: 10px 12px;
  border: 1px solid #b7eb8f;
  border-radius: 8px;
  background: #f6ffed;
}

.doc-header {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 10px;
  min-width: 0;
}

.filename {
  min-width: 0;
  margin: 0;
  font-weight: 500;
  color: #222;
  overflow-wrap: anywhere;
}

.doc-status {
  flex-shrink: 0;
  padding: 1px 8px;
  border-radius: 999px;
  background: #fff;
  color: #389e0d;
  font-size: 12px;
}

.doc-size {
  font-size: 12px;
  color: #888;
}

.fidelity-note {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: #8c6d1f;
}

.doc-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.start-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 12px;
  min-width: 0;
}

.start-hint {
  min-width: 0;
  font-size: 13px;
  color: #888;
  overflow-wrap: anywhere;
}

.billing-tag {
  flex-shrink: 0;
  padding: 1px 8px;
  border: 1px solid #b7eb8f;
  border-radius: 999px;
  background: #f6ffed;
  color: #389e0d;
  font-size: 12px;
  white-space: nowrap;
}

.step-error {
  min-width: 0;
}

.step-notice {
  margin: 0;
  font-size: 13px;
  color: #555;
}

.step-note {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: #999;
}

/* ---- 报告阶段 ---- */
.report-bar {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
  padding: 12px 14px;
  border: 1px solid #e0e0e0;
  border-radius: 12px;
  background: #fff;
}

.report-bar-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px 12px;
}

.copy-note {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: #888;
  overflow-wrap: anywhere;
}

.copy-alert {
  min-width: 0;
}

@media (max-width: 767px) {
  .blind-check-plugin {
    padding: 10px;
  }

  .top-bar {
    margin: -10px -10px 0;
  }

  .panel-header {
    padding: 10px;
  }

  .step {
    padding: 12px 10px;
  }

  .report-bar {
    padding: 10px;
  }
}

/* 窄任务窗格（Word / WPS 的面板约 400px 宽）：胶囊和 logo 缩一号；更窄时 logo 与账户条上下排 */
@media (max-width: 560px) {
  .panel-header {
    min-height: 56px;
  }

  .panel-logo {
    width: 96px;
  }

  .metric-pill {
    height: 27px;
    min-width: 80px;
    font-size: 10px;
  }

  .metric-pill::before {
    flex-basis: 15px;
    width: 15px;
    height: 18px;
  }
}

@media (max-width: 390px) {
  .panel-header {
    align-items: flex-start;
    flex-direction: column;
    padding: 10px 3px;
  }

  .account-strip {
    width: 100%;
  }

  .metric-pill {
    flex: 1;
  }
}
</style>
