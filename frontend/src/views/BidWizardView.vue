<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { Modal, Tag } from "ant-design-vue";
import {
  analyzeTenderDocument,
  deleteTenderDocument as apiDeleteTenderDocument,
  archiveWizard,
  cancelWritingTask,
  confirmSpec,
  createWizard,
  deleteWizard,
  estimateIndexCost,
  estimateReviewTask,
  createReviewTask,
  estimateReviewContinue,
  createReviewContinueTask,
  generateCapabilityMap as apiGenerateCapability,
  generateQuestionnaire,
  generateQuestionnaireRound,
  generateSpec,
  getLatestWritingTask,
  getMaterialIndex,
  getWizard,
  getWizardAccess,
  getWritingSectionContent,
  listMaterials,
  listWizards,
  listWritingSections,
  markSectionWritten,
  materialUploadUrl,
  regenerateWritingSection,
  resetWrittenSections,
  listLatestSections,
  restoreWizard,
  adoptSidebarAnswer as apiAdoptAnswer,
  askSidebarQuestion as apiAskQuestion,
  deleteMaterial as apiDeleteMaterial,
  createWritingTask,
  rollbackSpec as apiRollbackSpec,
  reindexMaterial as apiReindexMaterial,
  reviseSpec as apiReviseSpec,
  saveCapability as apiSaveCapability,
  saveRequirements as apiSaveRequirements,
  saveSpec as apiSaveSpec,
  updateWizardStage,
  uploadMaterial as apiUploadMaterial,
  uploadTender as apiUploadTender,
  wizardStreamUrl,
  wizardToken,
  GENERATION_WORD_COUNT_MAX,
  GENERATION_WORD_COUNT_MIN,
  GENERATION_WORD_COUNT_PRESETS,
  GENERATION_OUTLINE_DEPTH_CHOICES,
  OUTLINE_DEPTH_DEFAULT,
  OUTLINE_MAX_NODES,
  SPEC_ARTICLE_COUNT_MAX,
  SPEC_ARTICLE_COUNT_MIN,
  SPEC_CHARTS_MAX,
  SPEC_LEVEL_MAX,
  SPEC_SUMMARY_MAX_CHARS,
  SPEC_TEXT_COUNT_MAX,
  SPEC_TEXT_COUNT_MIN,
  SPEC_TITLE_MAX_CHARS,
  introPlanWords,
  maxWritableWords,
  plannedWords,
  writablePlanWords,
  type GenerationOptions,
  type GenerationPart,
  type CapabilityStance,
  type CapabilityConfidence,
  type Wizard,
  type WizardCapabilityItem,
  type WizardStyleCard,
  type WizardDocCheck,
  type WizardFigStats,
  type WizardListItem,
  type WizardMaterial,
  type WizardQaHistoryItem,
  type WizardQuestion,
  type WizardScoreCoverage,
  type WizardSection,
  type WizardSpecNode,
  type WizardWritingTask,
  type WizardStage,
} from "@/api/bidWizard";
import { documentsApi, projectsApi } from "@/api/client";
import type { Document } from "@/types";
import {
  useVstoBridge,
  VSTO_CAPABILITY,
  type VstoStyleDescription,
  type VstoStyleInfo,
} from "@/composables/useVstoBridge";
import { useAuthStore } from "@/stores/auth";
import { useBillingStore } from "@/stores/billing";
import { prepareChartAssets, splitMermaidFences, svgToDataUrl } from "@/utils/chartAssets";
import { renderMarkdown } from "@/utils/markdown";
import { isLegacyOfficeFilename, partitionLegacyFiles } from "@/utils/uploadValidation";
import StatusDot from "@/components/StatusDot.vue";
import RechargeEntry from "@/components/billing/RechargeEntry.vue";
import { notifyInsufficientBalance, openRecharge } from "@/components/billing/recharge";
import logoUrl from "@/assets/images/ui/common-logo-black.png";
import iconWallet from "@/assets/images/ui/metric-icon-wallet.png";
import iconPoints from "@/assets/images/ui/metric-icon-points.png";

const bridge = useVstoBridge();
const authStore = useAuthStore();
const billingStore = useBillingStore();

function formatMetric(value: number) {
  return new Intl.NumberFormat("zh-CN").format(Math.round(value || 0));
}

/** 余额条只读展示：静默刷新，失败不打断向导（与暗标检查页同口径）。 */
function refreshWallet() {
  void billingStore.fetchWallet().catch(() => undefined);
}

/** 未充值用户进入向导时的一次性说明（2026-11-29 用户决策：付费墙后移到「生成大纲」）。
 *  同一账号只提示一次，记在 localStorage；余额 > 0 的用户不提示。 */
const FREE_TRIAL_NOTICE_KEY = "bjt.bidWizard.freeTrialNotice.v1";

async function notifyFreeTrialOnce() {
  try {
    await billingStore.fetchWallet();
  } catch {
    return; // 钱包读不到就不提示，不影响向导
  }
  if (view.value !== "wizard" || billingStore.privateCloud) return;
  if ((billingStore.wallet?.total_balance_points ?? 0) > 0) return;
  const userId = authStore.user?.id || "";
  const key = userId ? `${FREE_TRIAL_NOTICE_KEY}:${userId}` : FREE_TRIAL_NOTICE_KEY;
  let seen = false;
  try {
    seen = localStorage.getItem(key) === "1";
  } catch {
    /* 隐私模式等场景忽略 */
  }
  if (seen) return;
  try {
    localStorage.setItem(key, "1");
  } catch {
    /* ignore */
  }
  Modal.info({
    title: "免费试用说明",
    content:
      "解读招标文件与需求问卷可免费试用；生成编写大纲起需要消耗积分。" +
      "免费试用每个自然日有次数上限，用完后充值即可继续。",
    okText: "我知道了",
  });
}

/** 钱包已读且可用点数 ≤ 0：大纲阶段在按钮旁常驻一行「需要点数 + 去充值」。
 *  私有云形态不显示——钱包字段映射的是企业剩余次数，没有充值入口。 */
const zeroBalance = computed(
  () =>
    !billingStore.privateCloud &&
    billingStore.wallet !== null &&
    billingStore.wallet.total_balance_points <= 0,
);

// ---- 文档连接三态（与暗标检查页 hero 卡同语义）：ready / busy（连接中）/ disconnected ----
// useVstoBridge 只在收到 bjt.vsto.context 时置 contextReady，没有"连接中"与"超时"概念；
// 这里补一个连接窗口：ready 消息发出后 20s 内算连接中，超时转为已断开并露出「重新连接文档」。
const BRIDGE_CONNECT_TIMEOUT_MS = 20_000;
const bridgeConnecting = ref(false);
let bridgeConnectTimer: ReturnType<typeof setTimeout> | null = null;

function clearBridgeConnectTimer() {
  if (bridgeConnectTimer) {
    clearTimeout(bridgeConnectTimer);
    bridgeConnectTimer = null;
  }
}

function beginBridgeConnect() {
  if (!bridge.available.value || bridge.contextReady.value) return;
  bridgeConnecting.value = true;
  clearBridgeConnectTimer();
  bridgeConnectTimer = setTimeout(() => {
    bridgeConnectTimer = null;
    bridgeConnecting.value = false;
  }, BRIDGE_CONNECT_TIMEOUT_MS);
}

/** 重发 bjt.vsto.ready：插件侧只是重新推送一次文档上下文（QueueBlindDocumentContext），无副作用。 */
function reconnectDocument() {
  if (bridgeState.value !== "disconnected") return;
  beginBridgeConnect();
  bridge.postBridge({ type: "bjt.vsto.ready" });
}

watch(
  () => bridge.contextReady.value,
  (ready) => {
    if (!ready) return;
    bridgeConnecting.value = false;
    clearBridgeConnectTimer();
  },
);

const bridgeState = computed<"ready" | "busy" | "disconnected">(() => {
  if (bridge.contextReady.value) return "ready";
  if (bridge.available.value && bridgeConnecting.value) return "busy";
  return "disconnected";
});
const documentName = computed(() => bridge.documentContext.value?.document_name || "");

/** 向导锚点书签（常量，与单章书签名一起由页面生成、插件只接收）。 */
const ANCHOR_BOOKMARK = "AI_WIZARD_ANCHOR";
function sectionBookmarks(nodeId: string): { start: string; end: string } {
  const safe = nodeId.replace(/[^0-9A-Za-z]/g, "_").slice(0, 24);
  return { start: `AIWIZ_${safe}_S`, end: `AIWIZ_${safe}_E` };
}

const STAGES: { key: WizardStage; title: string; hint: string; guide: string }[] = [
  {
    key: "material",
    title: "素材准备",
    hint: "上传招标文件与公司素材，AI 自动分段索引",
    guide: "推荐顺序：① 上传招标文件（必传）→ ② AI 解读招标要素 → ③ 按建议补齐公司素材。素材越全，后续写得越准。",
  },
  {
    key: "requirement",
    title: "需求确认",
    hint: "AI 提问挖掘编写需求，可采纳素材建议答案",
    guide: "从上到下依次确认：① 生成要求（字数必填*）→ ② 需求问答 → ③ 应答口径 → ④ 额外需求，然后点「下一步：编写大纲」。",
  },
  {
    key: "outline",
    title: "编写大纲",
    hint: "目录＋每章摘要＋图表规划，可手工或 AI 修改",
    guide: "先生成大纲（可选目录层数，默认 4 级），再按需调整（拖拽排序 / 编辑摘要 / AI 一句话修改）。确认后进入撰写——确认前可反复调整，撰写中修改大纲需重新生成对应章。",
  },
  {
    key: "writing",
    title: "逐章撰写",
    hint: "逐章生成并写入 Word，每章可单独撤销/重生成",
    guide: "点「开始撰写」全文云端生成（先在 Word 中点好插入位置）→ 推荐先 AI 审读优化 → 统一写入 Word；机检不合格项自动修复。",
  },
];
const STEP_WORDS = ["一", "二", "三", "四"];
const stageIndexOf: Record<string, number> = { material: 0, requirement: 1, outline: 2, writing: 3 };
const STAGE_TITLES: Record<string, string> = Object.fromEntries(
  STAGES.map((stage) => [stage.key, stage.title]),
);

const access = ref<{ enabled: boolean; mode: string } | null>(null);
const wizard = ref<Wizard | null>(null);
const loading = ref(true);
const pageError = ref("");
const busy = ref(""); // 当前阻塞交互的操作名（按钮态）

// =============================================================== 项目列表（§4.0 入口）

const view = ref<"list" | "wizard">("list");
/** 完整操作指引面板开关（2026-10-25：用户要完整操作指引——hero 常驻入口，随时可看）。 */
const showGuide = ref(false);
const projectList = ref<{ active: WizardListItem[]; archived: WizardListItem[] } | null>(null);
const newListName = ref("");
const archivedExpanded = ref(false);
const renaming = ref<{ wizardId: string; projectId: string; name: string } | null>(null);

function isWriting(item: WizardListItem): boolean {
  const status = item.latest_writing_task?.status;
  return status === "pending" || status === "running";
}

function formatTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString("zh-CN", {
    hour12: false,
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

async function loadProjectList() {
  projectList.value = await listWizards();
}

/** 进入（或切换到）某个向导：全量重置本地状态后按目标状态恢复（含撰写 SSE 回填）。 */
async function enterWizard(wizardId: string) {
  resetLocalState();
  wizard.value = await getWizard(wizardId);
  view.value = "wizard";
  questionnaire.value = wizard.value.questionnaire?.questions || [];
  for (const question of questionnaire.value) ensureAnswerDraft(question);
  loadGenerationOptionsFromWizard();
  loadQaHistoryFromWizard();
  loadSpecFromWizard();
  await Promise.all([loadTenderDoc(), loadMaterials()]);
  startMaterialPoll();
  if (wizard.value.stage === "writing") await resumeWriting();
  void scrollQaThreadToBottom();
  // 零余额用户：进来说明一次「解读与问卷免费、生成大纲要点数」（同账号只提示一次）
  void notifyFreeTrialOnce();
}

function onCreateProject() {
  if (busy.value) return;
  void withBusy("create", async () => {
    const created = await createWizard({
      project_name: newListName.value.trim() || undefined,
    });
    newListName.value = "";
    await enterWizard(created.id);
  });
}

function onOpenProject(item: WizardListItem) {
  if (busy.value) return;
  void withBusy("open", async () => {
    await enterWizard(item.wizard_id);
  });
}

/** 返回项目列表：不停云端撰写任务（列表以「撰写中」徽标展示，重进自动恢复 SSE）。 */
function onBackToList() {
  if (!wizard.value || busy.value) return;
  resetLocalState();
  wizard.value = null;
  view.value = "list";
  void withBusy("list", async () => {
    await loadProjectList();
  });
}

function onArchiveProject(item: WizardListItem) {
  Modal.confirm({
    title: "归档该项目？",
    content: "归档后从「进行中」收起，可随时恢复继续；数据保留在云端。",
    okText: "归档",
    cancelText: "取消",
    onOk: () =>
      withBusy("list", async () => {
        await archiveWizard(item.wizard_id);
        await loadProjectList();
      }),
  });
}

function onRestoreProject(item: WizardListItem) {
  void withBusy("list", async () => {
    await restoreWizard(item.wizard_id);
    await loadProjectList();
  });
}

function onDeleteProject(item: WizardListItem) {
  Modal.confirm({
    title: "永久删除该项目？",
    content: "素材与生成产物将永久删除、不可恢复；已消耗积分不退。请确认不再需要该项目。",
    okText: "永久删除",
    okType: "danger",
    cancelText: "取消",
    onOk: () =>
      withBusy("list", async () => {
        await deleteWizard(item.wizard_id);
        await loadProjectList();
      }),
  });
}

function startRename(item: WizardListItem) {
  renaming.value = { wizardId: item.wizard_id, projectId: item.project_id, name: item.project_name };
}

function saveRename() {
  if (!renaming.value) return;
  const { projectId, name } = renaming.value;
  const trimmed = name.trim();
  if (!trimmed) {
    pageError.value = "项目名称不能为空";
    return;
  }
  void withBusy("rename", async () => {
    await projectsApi.update(projectId, { name: trimmed.slice(0, 200) });
    renaming.value = null;
    await loadProjectList();
  });
}

function friendlyError(error: unknown, fallback: string): string {
  const err = error as { status?: number; detail?: unknown; response?: { status?: number; data?: { detail?: unknown } }; message?: string };
  const status = err?.status ?? err?.response?.status;
  const detail = err?.detail ?? err?.response?.data?.detail;
  if (status === 402) {
    return (detail && typeof detail === "object" && "message" in detail)
      ? String((detail as { message?: string }).message)
      : "余额不足，请先充值后再使用标书生成";
  }
  if (status === 409 && detail && typeof detail === "object" && "code" in detail
    && (detail as { code?: string }).code === "ACTIVE_BILLING_TASK_EXISTS") {
    return "您有正在进行的 AI 任务（检查/生成/润色/素材索引），请等待完成或取消后再试";
  }
  if (typeof detail === "string" && detail) return detail;
  if (detail && typeof detail === "object" && "message" in detail) {
    return String((detail as { message?: string }).message || fallback);
  }
  return error instanceof Error ? error.message : fallback;
}

/** busy 互斥执行；返回是否完整执行（false = 撞锁或出错，错误已写 pageError）。 */
async function withBusy(name: string, action: () => Promise<void>): Promise<boolean> {
  if (busy.value) return false;
  busy.value = name;
  pageError.value = "";
  try {
    await action();
    return true;
  } catch (error) {
    // 402 计费闸门弹「点数余额不足」提示框（含去充值入口），覆盖撰写/重生成/审读/问答等
    // 所有经 withBusy 的计费提交；其余错误维持页面文案
    if (!notifyInsufficientBalance(error, "积分余额不足，无法发起任务。")) {
      pageError.value = friendlyError(error, "操作失败，请稍后重试");
    }
    return false;
  } finally {
    busy.value = "";
    refreshWallet();
  }
}

async function refreshWizard() {
  if (!wizard.value) return;
  wizard.value = await getWizard(wizard.value.id);
}

const stageIndex = computed(() => stageIndexOf[wizard.value?.stage || "material"] ?? 0);
const bridgeStateText = computed(() => {
  if (bridgeState.value === "ready") return "已连接文档";
  if (!bridge.available.value) return "未检测到 Word 插件桥（仍可完成前三阶段）";
  return bridgeState.value === "busy" ? "正在连接 Word 文档" : "文档连接已断开（写入阶段需重新连接）";
});

async function gotoStage(index: number) {
  if (!wizard.value || busy.value) return;
  if (index === stageIndex.value) return;
  // 素材未解析完不允许前进到需求确认（2026-10-24 用户反馈）：进途任务只等不拦
  if (stageIndex.value === 0 && index > 0 && requirementGateText.value) return;
  if (index > stageIndex.value && index >= 3 && !wizard.value.spec_confirmed_at) return;
  await withBusy("stage", async () => {
    wizard.value = await updateWizardStage(wizard.value!.id, STAGES[index].key);
  });
}

// =============================================================== 阶段 1：素材准备

const tenderDocs = ref<Document[]>([]);
const materials = ref<WizardMaterial[]>([]);
const tenderUploading = ref(false);
const materialUploading = ref(false);
const uploadProgressText = ref("");
let materialPollTimer: ReturnType<typeof setInterval> | null = null;
let tenderPollTimer: ReturnType<typeof setInterval> | null = null;

async function loadTenderDoc() {
  if (!wizard.value) return;
  try {
    const docs = await documentsApi.list(wizard.value.project_id);
    tenderDocs.value = docs.filter((item) => item.doc_type === "tender");
    if (tenderDocs.value.some((item) => item.status === "pending" || item.status === "parsing")) {
      startTenderPoll();
    }
  } catch {
    /* 入口静默，操作时报错 */
  }
}

function startTenderPoll() {
  stopTenderPoll();
  if (!wizard.value) return;
  const projectId = wizard.value.project_id;
  tenderPollTimer = setInterval(async () => {
    try {
      const docs = await documentsApi.list(projectId);
      tenderDocs.value = docs.filter((item) => item.doc_type === "tender");
      const active = tenderDocs.value.some(
        (item) => item.status === "pending" || item.status === "parsing",
      );
      if (!active) stopTenderPoll();
    } catch {
      /* keep polling */
    }
  }, 2_000);
}

function stopTenderPoll() {
  if (tenderPollTimer) {
    clearInterval(tenderPollTimer);
    tenderPollTimer = null;
  }
}

async function loadMaterials() {
  if (!wizard.value) return;
  materials.value = await listMaterials(wizard.value.id);
}

function startMaterialPoll() {
  stopMaterialPoll();
  if (!wizard.value) return;
  materialPollTimer = setInterval(async () => {
    try {
      await loadMaterials();
      const active = materials.value.some(
        (item) => item.index_status === "pending" || item.index_status === "indexing",
      );
      const parsing = materials.value.some(
        (item) => item.doc_status === "pending" || item.doc_status === "parsing",
      );
      if (!active && !parsing) {
        stopMaterialPoll();
        refreshWallet(); // 素材索引是计费微任务，索引收口后余额条才有变化
      }
    } catch {
      /* keep polling */
    }
  }, 3_000);
}

function stopMaterialPoll() {
  if (materialPollTimer) {
    clearInterval(materialPollTimer);
    materialPollTimer = null;
  }
}

function onUploadTender(event: Event) {
  const input = event.target as HTMLInputElement;
  const files = Array.from(input.files || []);
  input.value = "";
  if (!files.length || !wizard.value) return;
  // 旧版 .doc/.xls 拦截（后端解析必败）：出队提示，其余文件继续
  const { accepted, warnings } = partitionLegacyFiles(files);
  if (warnings.length) {
    Modal.warning({
      title: "已跳过旧版格式文件",
      content: warnings.join("") + (accepted.length ? `其余 ${accepted.length} 份继续上传。` : ""),
    });
  }
  if (!accepted.length) return;
  void withBusy("tender", async () => {
    // 支持多份（正文 + 补遗/澄清等）：逐份上传；任一文件变化后端清空旧解读
    tenderUploading.value = true;
    try {
      for (const file of accepted) {
        await apiUploadTender(wizard.value!.id, file);
      }
      await Promise.all([refreshWizard(), loadTenderDoc()]);
    } finally {
      tenderUploading.value = false;
    }
  });
}

function onDeleteTenderDocument(documentId: string) {
  if (!wizard.value) return;
  void withBusy("tender", async () => {
    await apiDeleteTenderDocument(wizard.value!.id, documentId);
    await Promise.all([refreshWizard(), loadTenderDoc()]);
  });
}

/** 批量上传素材（2026-10-23 修复）：单份失败不中断整批；409（活跃计费任务满——
 *  素材索引任务实测 5-45s 结算）按退避重试；402 余额不足或 409 重试耗尽则终止整批。
 *  此前串行循环遇 409 直接抛出且跳过列表刷新，导致 24 份传成功 5 份界面却毫无显示。 */
async function uploadMaterialsResilient(
  files: File[],
  category: string | null,
  onProgress?: (done: number, total: number) => void,
): Promise<{ uploaded: WizardMaterial[]; failed: { name: string; reason: string }[]; abortedReason?: string }> {
  const uploaded: WizardMaterial[] = [];
  const failed: { name: string; reason: string }[] = [];
  for (let index = 0; index < files.length; index += 1) {
    const file = files[index];
    for (let attempt = 0; ; attempt += 1) {
      try {
        uploaded.push((await apiUploadMaterial(wizard.value!.id, file, category)) as WizardMaterial);
        break;
      } catch (error) {
        const status = (error as { status?: number }).status;
        const reason = friendlyError(error, "上传失败");
        if (status === 402) {
          // 弹「点数余额不足」提示框（一键去充值）；abortedReason 仍带回页面说明中止原因
          notifyInsufficientBalance(error, "积分余额不足，已中止剩余素材上传。");
          return { uploaded, failed, abortedReason: reason };
        }
        if (status === 409) {
          if (attempt >= 8) {
            return {
              uploaded,
              failed,
              abortedReason: "素材索引任务并发已达上限且持续未释放，已上传的素材不受影响，请稍等一分钟再继续上传剩余素材",
            };
          }
          await new Promise((resolve) => setTimeout(resolve, 3000 + attempt * 2000));
          continue;
        }
        failed.push({ name: file.name, reason });
        break;
      }
    }
    onProgress?.(index + 1, files.length);
  }
  return { uploaded, failed };
}

function onUploadMaterials(event: Event) {
  const input = event.target as HTMLInputElement;
  const files = Array.from(input.files || []);
  input.value = "";
  if (!files.length || !wizard.value) return;
  // 旧版 .doc/.xls 拦截：与招标文件同口径，出队提示、其余继续（不计入预估与计费确认）
  const { accepted, warnings } = partitionLegacyFiles(files);
  if (warnings.length) {
    Modal.warning({
      title: "已跳过旧版格式文件",
      content: warnings.join(""),
    });
  }
  if (!accepted.length) return;
  void withBusy("material", async () => {
    // 上传前预估确认（决策 17a）：token 量级 + 约点数，实际按用量计费
    const estimate = await estimateIndexCost(
      accepted.reduce((sum, file) => sum + file.size, 0),
    ).catch(() => null);
    let costText = "按实际用量计费";
    if (estimate) {
      costText = `预计索引消耗约 ${(estimate.estimated_tokens / 1000).toFixed(1)} 千 token`;
      if (estimate.estimated_points != null) costText += `（约 ${estimate.estimated_points} 积分）`;
    }
    const confirmed = await new Promise<boolean>((resolve) => {
      Modal.confirm({
        title: "确认上传素材？",
        content: `已选 ${accepted.length} 份素材，${costText}（上传后自动建立索引，费用计入账户）`,
        okText: "上传并索引",
        cancelText: "取消",
        onOk: () => resolve(true),
        onCancel: () => resolve(false),
      });
    });
    if (!confirmed) return;
    materialUploading.value = true;
    const outcome = await uploadMaterialsResilient(accepted, localCategory.value || null, (done, total) => {
      uploadProgressText.value = `上传中 ${done}/${total}…`;
    }).finally(() => {
      materialUploading.value = false;
      uploadProgressText.value = "";
    });
    // 无论整批结果如何，已成功的素材必须立即显示：列表刷新与轮询不再被异常跳过
    await Promise.all([refreshWizard(), loadMaterials()]);
    startMaterialPoll();
    if (outcome.abortedReason) {
      pageError.value = outcome.abortedReason;
    } else if (outcome.failed.length) {
      Modal.warning({
        title: "部分素材上传失败",
        content: `已上传 ${outcome.uploaded.length}/${accepted.length} 份，失败 ${outcome.failed.length} 份（可稍后重试）：${outcome.failed.map((item) => item.name).join("、")}`,
      });
    }
  });
}

// ---- 从客户端选取（M2 决策 33/34：只接文件类 12 分类，classify_name 直传 category）----

const CLIENT_CATEGORIES: { id: string; name: string }[] = [
  { id: "MaterialProgramme", name: "素材-方案" },
  { id: "MaterialGallery", name: "素材-图库" },
  { id: "StandardSpecification", name: "素材-标准规范" },
  { id: "MaterialLetters", name: "素材-函件" },
  { id: "MaterialTemplate", name: "素材-模板" },
  { id: "HistoryDoc", name: "素材-历史模板" },
  { id: "BaseInfo", name: "企业-基本信息" },
  { id: "Organization", name: "企业-组织架构" },
  { id: "Certification", name: "企业-资质证照" },
  { id: "Performance", name: "企业-业绩履历" },
  { id: "Finance", name: "企业-财务报表" },
  { id: "OtherInfo", name: "企业-其他资料" },
];
const CATEGORY_OPTIONS = [{ id: "", name: "不设置分类" }, ...CLIENT_CATEGORIES, { id: "其他", name: "其他" }];

const materialSource = ref<"local" | "client">("local");
const localCategory = ref("");
const clientCategory = ref("");
interface ClientMaterialItem {
  id: string;
  classify_id: string | null;
  classify_name: string | null;
  original_filename: string | null;
  url: string | null;
}
const clientItems = ref<ClientMaterialItem[]>([]);
const clientLoading = ref(false);
const clientError = ref("");
const clientUnavailable = ref(false); // 客户端未启动/插件缺失 → 置灰降级，不阻断
const clientChecked = ref<Set<string>>(new Set());
const clientUploading = ref(false);
const clientProgress = ref({ done: 0, total: 0 });

async function loadClientMaterials() {
  if (!bridge.available.value) {
    clientUnavailable.value = true;
    clientError.value = "需要从 Word 任务面板打开本页才能读取客户端素材库";
    return;
  }
  clientLoading.value = true;
  clientError.value = "";
  clientUnavailable.value = false;
  try {
    const result = await bridge.listClientMaterials(clientCategory.value || undefined);
    if (!result.success) {
      clientUnavailable.value = /客户端/.test(result.error || "");
      throw new Error(result.error || "读取客户端素材库失败");
    }
    const data = (result.data as { items?: ClientMaterialItem[] } | undefined) || {};
    clientItems.value = data.items || [];
  } catch (error) {
    clientError.value = error instanceof Error ? error.message : "读取客户端素材库失败";
    clientItems.value = [];
  } finally {
    clientLoading.value = false;
  }
}

function onClientCategoryChange(id: string) {
  clientCategory.value = id;
  clientChecked.value = new Set();
  void loadClientMaterials();
}

function toggleClientItem(id: string) {
  if (clientChecked.value.has(id)) clientChecked.value.delete(id);
  else clientChecked.value.add(id);
}

function onUploadFromClient() {
  if (!wizard.value || busy.value) return;
  const picked = clientItems.value.filter(
    (item) => clientChecked.value.has(String(item.id)) && item.url,
  );
  if (!picked.length) {
    clientError.value = "所选素材缺少本机文件路径，无法上传；请刷新列表后重新勾选";
    return;
  }
  // 客户端素材库可能存有旧版 .doc/.xls（桥只回文件名没有 File 对象，按扩展名拦截）
  const legacyItems = picked.filter((item) =>
    isLegacyOfficeFilename(item.original_filename || item.url || ""),
  );
  const uploadable = picked.filter((item) => !legacyItems.includes(item));
  if (!uploadable.length) {
    clientError.value = "所选素材均为旧版 .doc/.xls 格式，暂不支持解析；请先在 Office 中另存为 .docx/.xlsx 后再选取。";
    return;
  }
  const skipped = clientChecked.value.size - picked.length;
  const legacySkipped = legacyItems.length;
  const items = uploadable.map((item) => ({
    id: String(item.id),
    url: item.url!,
    filename: item.original_filename || (item.url || "").split(/[\\/]/).pop() || String(item.id),
  }));
  clientError.value = "";
  // 桥列表无文件大小，无法按字节预估（决策 17a 的预估弹窗退化为通用文案）
  Modal.confirm({
    title: "上传所选客户端素材？",
    content: `已选 ${items.length} 份素材${skipped ? `（另 ${skipped} 份缺少本机路径已跳过）` : ""}${legacySkipped ? `（另 ${legacySkipped} 份旧版 .doc/.xls 已跳过）` : ""}，上传后自动建立索引（按实际用量计费，费用计入账户）`,
    okText: "上传并索引",
    cancelText: "取消",
    onOk: () =>
      withBusy("clientMaterial", async () => {
        clientUploading.value = true;
        clientProgress.value = { done: 0, total: items.length };
        try {
          const result = await bridge.uploadClientMaterials(
            items,
            materialUploadUrl(wizard.value!.id),
            wizardToken() || "",
            clientCategory.value
              ? CLIENT_CATEGORIES.find((item) => item.id === clientCategory.value)?.name || undefined
              : undefined,
            {
              timeoutMs: 300_000,
              onProgress: (done, total) => {
                clientProgress.value = { done, total };
              },
            },
          );
          const rows = (result.results as Array<{ filename?: string; success?: boolean; error?: string | null }>) || [];
          if (!rows.length) {
            throw new Error(result.error || "上传失败，请稍后重试");
          }
          const failed = rows.filter((row) => !row.success);
          if (failed.length) {
            const message = `${failed.length}/${rows.length} 份素材上传失败：${failed
              .slice(0, 3)
              .map((row) => (row.filename ? `${row.filename}（${row.error || "未知原因"}）` : row.error || ""))
              .filter(Boolean)
              .join("；")}`;
            pageError.value = message;
            clientError.value = message;
          }
          clientChecked.value = new Set();
          await Promise.all([refreshWizard(), loadMaterials()]);
          startMaterialPoll();
        } catch (error) {
          // 页顶 pageError 在窄任务面板里常滚出视野，素材区就近再显示一份
          clientError.value = error instanceof Error ? error.message : "上传失败，请稍后重试";
          throw error;
        } finally {
          clientUploading.value = false;
        }
      }),
  });
}

function removeMaterial(item: WizardMaterial) {
  if (!wizard.value) return;
  Modal.confirm({
    title: "删除素材？",
    content: `${item.original_filename || "该素材"} 将从素材池移除，相关需求与大纲会标记为过期。`,
    okText: "删除",
    okType: "danger",
    cancelText: "取消",
    onOk: () =>
      withBusy("material", async () => {
        await apiDeleteMaterial(wizard.value!.id, item.document_id);
        await Promise.all([refreshWizard(), loadMaterials()]);
      }),
  });
}

function reindexFailed(item: WizardMaterial) {
  if (!wizard.value) return;
  void withBusy("material", async () => {
    await apiReindexMaterial(wizard.value!.id, item.document_id);
    await loadMaterials();
    startMaterialPoll();
  });
}

const materialIndexModal = reactive({
  open: false,
  title: "",
  content: "",
  status: "",
});

function viewMaterialIndex(item: WizardMaterial) {
  if (!wizard.value) return;
  void withBusy("material", async () => {
    const result = await getMaterialIndex(wizard.value!.id, item.document_id);
    materialIndexModal.title = item.original_filename || "素材索引";
    materialIndexModal.status = result.index_status;
    materialIndexModal.content = result.index_content || "（索引尚未生成）";
    materialIndexModal.open = true;
  });
}

const tenderReady = computed(
  () =>
    tenderDocs.value.length > 0 &&
    tenderDocs.value.every((item) => item.status === "parsed"),
);
const indexSummary = computed(() => {
  const indexed = materials.value.filter((item) => item.index_status === "indexed").length;
  const indexing = materials.value.filter(
    (item) => item.index_status === "pending" || item.index_status === "indexing",
  ).length;
  const failed = materials.value.filter((item) => item.index_status === "failed").length;
  return { indexed, indexing, failed };
});

/** 素材池卡片级汇总灯：全绿=就绪，在途=呼吸，有失败=红。 */
const materialPoolStatus = computed<{ tone: "running" | "done" | "error"; text: string } | null>(() => {
  if (!materials.value.length) return null;
  if (indexSummary.value.failed) return { tone: "error", text: `${indexSummary.value.failed} 份索引失败` };
  const inFlight =
    indexSummary.value.indexing > 0 ||
    materials.value.some((item) => item.doc_status === "pending" || item.doc_status === "parsing");
  if (inFlight) return { tone: "running", text: "索引进行中（后台执行，可离开此页）" };
  return { tone: "done", text: "素材就绪" };
});

/** 阶段导航的「后台仍在推进」呼吸点：挂在当前阶段上（解析/索引在途或任一交互任务运行中）。 */
const stageLive = computed(() => {
  if (stageIndex.value === 0) {
    const parsing = tenderDocs.value.some((item) => item.status === "pending" || item.status === "parsing");
    if (parsing || indexSummary.value.indexing > 0) return true;
  }
  return Boolean(busy.value);
});

/** 进入需求确认的门槛（2026-10-24 用户反馈）：招标文件解析完 + 素材池无解析/索引进途。
 *  失败不阻断（进步骤二仍可重试索引）；返回空串=放行，非空=按钮禁用文案。 */
const requirementGateText = computed(() => {
  if (!tenderReady.value) return "等待招标文件解析…";
  const parsing = materials.value.filter(
    (item) => item.doc_status === "pending" || item.doc_status === "parsing",
  ).length;
  if (parsing) return `素材解析中（${parsing} 份）…`;
  if (indexSummary.value.indexing > 0) return `素材索引中（${indexSummary.value.indexing} 份）…`;
  return "";
});

/** AI 招标解读（§4.2：解读后驱动用户补素材）。 */
interface SuggestedMaterial {
  name: string;
  reason?: string;
}
const analysis = computed<Record<string, unknown> | null>(
  () => (wizard.value?.analysis as Record<string, unknown>) || null,
);
/** 解读 basic 全部字段逐行 key:value（联调反馈：比挑几个字段平铺更易读）。 */
const analysisBasicEntries = computed<[string, string][]>(() => {
  const raw = analysis.value?.basic;
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return [];
  return Object.entries(raw as Record<string, unknown>)
    .filter(([, value]) => value !== null && value !== undefined && String(value).trim() !== "")
    .map(([key, value]) => [String(key).trim(), String(value).trim()] as [string, string])
    .filter(([key]) => key !== "")
    .slice(0, 30);
});
/** 解读 basic 字段名 → 用户可读列名；模型偶发自造字段名时回落原样显示。 */
const BASIC_FIELD_LABELS: Record<string, string> = {
  project_name: "项目名称",
  tendering_unit: "招标单位",
  opening_date: "开标时间",
  bid_deadline: "投标截止时间",
  budget: "预算金额",
};
function basicFieldLabel(key: string): string {
  return BASIC_FIELD_LABELS[key] || key;
}
function analysisStrings(field: string): string[] {
  const raw = analysis.value?.[field];
  return Array.isArray(raw) ? (raw as unknown[]).map(String).filter(Boolean).slice(0, 50) : [];
}
const analysisRequirements = computed(() => analysisStrings("tender_requirements"));
const analysisScoring = computed(() => analysisStrings("scoring_criteria"));
/** 废标/否决条款（批次五 E4）：结构化 {title, requirement} 两行展示；存量平铺字符串兼容为 title-only。 */
const analysisRejection = computed<{ title: string; requirement: string }[]>(() => {
  const raw = analysis.value?.rejection_items;
  if (!Array.isArray(raw)) return [];
  return (raw as unknown[])
    .map((item) => {
      if (item && typeof item === "object") {
        const record = item as Record<string, unknown>;
        return { title: String(record.title || "").trim(), requirement: String(record.requirement || "").trim() };
      }
      return { title: String(item || "").trim(), requirement: "" };
    })
    .filter((item) => item.title)
    .slice(0, 50);
});
/** 评分台账（23 号 O2）：结构化得分点 {title, weight, criteria}——旧向导/无评分办法时为空（模板自动隐藏）。 */
const analysisScoringItems = computed<{ title: string; weight?: string; criteria?: string; isBusiness?: boolean }[]>(() => {
  const raw = analysis.value?.scoring_items;
  if (!Array.isArray(raw)) return [];
  return (raw as Record<string, unknown>[])
    .filter((item) => item && typeof item === "object" && typeof item.title === "string" && item.title.trim())
    .map((item) => ({
      title: String(item.title).trim(),
      weight: typeof item.weight === "string" ? item.weight.trim() : "",
      criteria: typeof item.criteria === "string" ? item.criteria.trim() : "",
      isBusiness: item.is_business === true,
    }))
    .slice(0, 30);
});
const suggestedMaterials = computed<SuggestedMaterial[]>(() => {
  const raw = analysis.value?.suggested_materials;
  if (!Array.isArray(raw)) return [];
  return (raw as SuggestedMaterial[]).filter((item) => item && typeof item.name === "string");
});

function onAnalyzeTender() {
  if (!wizard.value) return;
  if (!tenderReady.value) {
    pageError.value = "招标文件尚未解析完成，请稍候";
    return;
  }
  void withBusy("analysis", async () => {
    wizard.value = await analyzeTenderDocument(wizard.value!.id);
  });
}

// =============================================================== 阶段 2：需求确认

const questionnaire = ref<WizardQuestion[]>([]);
type AnswerState = { action: "answered" | "adopted" | "skipped" | "supplemented"; answer: string };
const answerDrafts = reactive<Record<string, AnswerState>>({});
const savedAtText = ref(""); // 本会话最近一次保存作答的时刻（HH:MM，反馈⑰：保存按钮挪进问卷卡片后就近提示）
// 反馈㉔：保存后 AI 评估被跳过的原因就近明示（作答无变化/待答已满/达轮数上限），作答再有改动即清空
const followupSkipNotice = ref("");

// ---- 生成要求（决策 38-42）：编写需求里固定的三项硬约束，随「保存作答」一并保存；字数在进入编写大纲时必填 ----
// 2026-10-23 产品要求：屏蔽商务应标编写——生成内容固定为技术部分（后端 schema/normalize 双侧同步收敛，此处只做固定展示）
const GEN_TECHNICAL_ONLY = "技术应标书（当前版本仅提供技术应标部分的编写）";
// 2026-10-24 用户反馈：废弃纯 mermaid 制图——图表引擎固定 bidfig（后端 schema/normalize 同步收敛存量 mermaid）
const genOptions = reactive<{
  parts: GenerationPart[];
  word_count: number | null;
  charts: boolean;
  fig_mode: "bidfig";
  outline_depth: number;
}>({
  parts: ["technical"],
  word_count: null,
  charts: true,
  fig_mode: "bidfig",
  outline_depth: OUTLINE_DEPTH_DEFAULT,
});
const genWordInput = ref<number | "">(""); // type=number 输入框原值（"" = 未填）
const genWordInputEl = ref<HTMLInputElement | null>(null);
const genOptionsError = ref(""); // 就近展示的必填/越界提示（页顶 pageError 易滚出视野）

function formatWordCount(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  if (value >= 10_000) {
    const wan = value / 10_000;
    return `${Number.isInteger(wan) ? wan : wan.toFixed(1)} 万字`;
  }
  return `${value.toLocaleString()} 字`;
}

/** 已保存的生成要求（wizard.requirements.generation_options）；存量向导可能没有。 */
function savedGenerationOptions(): GenerationOptions | null {
  const saved = wizard.value?.requirements?.generation_options;
  return saved && typeof saved === "object" ? saved : null;
}

/** 从向导恢复生成要求草稿（进入向导 / 保存后与后端规范化结果对齐）；无已存值回默认：仅技术、未填字数、配图。
 *  parts 固定技术（2026-10-23 商务屏蔽）；fig_mode 固定 bidfig（2026-10-24 废弃 mermaid）——
 *  均由后端收敛存量数据，前端不展示、不参与脏比对。 */
function loadGenerationOptionsFromWizard() {
  const saved = savedGenerationOptions();
  genOptions.parts = ["technical"];
  genOptions.word_count = typeof saved?.word_count === "number" ? saved.word_count : null;
  genOptions.charts = saved ? saved.charts !== false : true;
  genOptions.fig_mode = "bidfig";
  // 目录层数（2026-11-19）：存量数据无该字段=默认 4；越界值后端也会收敛，这里同步回退
  genOptions.outline_depth = (GENERATION_OUTLINE_DEPTH_CHOICES as readonly number[]).includes(
    saved?.outline_depth as number,
  )
    ? (saved!.outline_depth as number)
    : OUTLINE_DEPTH_DEFAULT;
  genWordInput.value = genOptions.word_count ?? "";
  genOptionsError.value = "";
}

function onGenWordInput() {
  const raw = genWordInput.value;
  genOptions.word_count = typeof raw === "number" && Number.isFinite(raw) ? Math.round(raw) : null;
  genOptionsError.value = "";
}

function pickWordPreset(value: number) {
  genWordInput.value = value;
  genOptions.word_count = value;
  genOptionsError.value = "";
}

const genWordCountError = computed(() => {
  const value = genOptions.word_count;
  if (value == null) return "";
  if (value < GENERATION_WORD_COUNT_MIN || value > GENERATION_WORD_COUNT_MAX) {
    return `字数须在 ${formatWordCount(GENERATION_WORD_COUNT_MIN)}～${formatWordCount(GENERATION_WORD_COUNT_MAX)} 之间`;
  }
  return "";
});

/** 大字数要求的可行性提示（2026-12-09 生产复盘：要求 100 万字只写出 22%，事前没有任何提示）：
 * 按目录层数估算一次生成最多能写多少字，超出时提示但不拦截。 */
const genWordMaxHint = computed(() => {
  const value = genOptions.word_count;
  if (value == null || genWordCountError.value) return "";
  const depth = genOptions.outline_depth ?? OUTLINE_DEPTH_DEFAULT;
  const max = maxWritableWords(depth);
  if (value <= max) return "";
  return `按 ${depth} 级目录估算，一次生成最多约能写 ${formatWordCount(max)}；${formatWordCount(value)} 的要求预计只能写足一部分。如需完整篇幅，可以减少目录层数，或分多个项目分别生成。`;
});

const genOptionsPayload = computed<GenerationOptions>(() => ({
  parts: [...genOptions.parts],
  word_count: genOptions.word_count,
  charts: genOptions.charts,
  fig_mode: genOptions.fig_mode,
  outline_depth: genOptions.outline_depth,
}));

const hasUnsavedGenOptions = computed(() => {
  const saved = savedGenerationOptions();
  const draft = genOptionsPayload.value;
  if (!saved) {
    return draft.word_count != null || draft.charts !== true;
  }
  // parts/fig_mode 已固定（商务屏蔽、mermaid 废弃）；outline_depth 归步骤三所有（2026-11-19 用户定位），
  // 步骤二无入口不会改动，不参与脏比对（payload 仍携带当前值回传，防整体覆盖时被重置）
  return (
    (saved.word_count ?? null) !== draft.word_count ||
    (saved.charts !== false) !== draft.charts
  );
});

function focusGenWordInput() {
  void nextTick(() => {
    genWordInputEl.value?.scrollIntoView({ block: "center", behavior: "smooth" });
    genWordInputEl.value?.focus();
  });
}

/** 有无未保存作答：与 requirements 已存状态逐题比对（未渲染过草稿的题视为未动过）。 */
const hasUnsavedAnswers = computed(() =>
  questionnaire.value.some((question) => {
    const draft = answerDrafts[question.id];
    if (!draft) return false;
    const saved = savedAnswerFor(question.id);
    const action = draft.action;
    const answer = action === "answered" ? draft.answer.trim() : "";
    if (!saved || !saved.action) {
      const defaultAction = question.suggested_answer ? "adopted" : "skipped";
      return action !== defaultAction || answer !== "";
    }
    if (saved.action !== action) return true;
    const savedAnswer = saved.action === "answered" ? String(saved.answer || "").trim() : "";
    return savedAnswer !== answer;
  }),
);
// 作答一有改动，"未触发 AI 评估"的说明就过时了（下次保存会真正评估），立即撤掉
watch(hasUnsavedAnswers, (dirty) => {
  if (dirty) followupSkipNotice.value = "";
});

/** 有无从未落库的作答（反馈㉖）：首批问题 / 新追加轮的题在首次保存前，哪怕一题没动、全用默认值
 *  （采纳建议/跳过），这次保存也会把它们首次写进 requirements——对 AI 而言就是"作答有变化"，
 *  必须触发评估；hasUnsavedAnswers 按反馈⑰口径把"未动过默认值"视为不脏，只管"有未保存修改"提示。 */
const hasUnpersistedAnswers = computed(() =>
  questionnaire.value.some((question) => !savedAnswerFor(question.id)?.action),
);
/** 这次保存是否会改变已落库的作答（评估触发与"无变化"提示共用此口径）。 */
const saveWillChangeAnswers = computed(() => hasUnsavedAnswers.value || hasUnpersistedAnswers.value);

const saveHintText = computed(() => {
  if (hasUnsavedAnswers.value || hasUnsavedGenOptions.value) {
    return savedAtText.value ? `已保存 ${savedAtText.value}，有未保存的修改` : "有未保存的修改";
  }
  return savedAtText.value ? `已保存 ${savedAtText.value}` : "";
});

/** 按轮分组（反馈⑱）：round≥2 为追问轮，组头显示轮次；首轮沿用主题分组样式。 */
const groupedRounds = computed(() => {
  const rounds: { round: number; groups: { topic: string; items: WizardQuestion[] }[] }[] = [];
  for (const question of questionnaire.value) {
    const roundNo = question.round || 1;
    let bucket = rounds.find((item) => item.round === roundNo);
    if (!bucket) {
      bucket = { round: roundNo, groups: [] };
      rounds.push(bucket);
    }
    let group = bucket.groups.find((item) => item.topic === question.topic);
    if (!group) {
      group = { topic: question.topic, items: [] };
      bucket.groups.push(group);
    }
    group.items.push(question);
  }
  rounds.sort((a, b) => a.round - b.round);
  return rounds;
});

/** 已保存的作答（wizard.requirements.questions）——刷新/重进页面后恢复草稿。 */
function savedAnswerFor(questionId: string): WizardQuestion | null {
  const saved = wizard.value?.requirements as { questions?: WizardQuestion[] } | null;
  return (saved?.questions || []).find((item) => item.id === questionId) || null;
}

function ensureAnswerDraft(question: WizardQuestion) {
  if (!answerDrafts[question.id]) {
    const saved = savedAnswerFor(question.id);
    if (saved?.action) {
      answerDrafts[question.id] = {
        action: saved.action,
        answer: saved.action === "answered" ? saved.answer || "" : "",
      };
    } else {
      answerDrafts[question.id] = {
        action: question.suggested_answer ? "adopted" : "skipped",
        answer: "",
      };
    }
  }
  return answerDrafts[question.id];
}

function onGenerateQuestionnaire() {
  if (!wizard.value) return;
  if (!tenderReady.value) {
    pageError.value = "招标文件尚未解析完成，请稍候";
    return;
  }
  void withBusy("questionnaire", async () => {
    // 带上生成要求卡当前选择：未勾商务时检查只针对技术部分（2026-10-07 需求①）
    wizard.value = await generateQuestionnaire(wizard.value!.id, genOptionsPayload.value);
    questionnaire.value = wizard.value.questionnaire?.questions || [];
    for (const question of questionnaire.value) ensureAnswerDraft(question);
  });
}

async function saveRequirementsInternal() {
  if (genWordCountError.value) {
    genOptionsError.value = genWordCountError.value;
    focusGenWordInput();
    throw new Error(genWordCountError.value);
  }
  const answers = questionnaire.value.map((question) => {
    const draft = ensureAnswerDraft(question);
    return {
      question_id: question.id,
      action: draft.action,
      answer: draft.action === "answered" ? draft.answer : null,
    };
  });
  // 生成要求随作答一并提交（决策 38）；字数可为空（草稿），必填在进入编写大纲时拦
  wizard.value = await apiSaveRequirements(wizard.value!.id, answers, genOptionsPayload.value);
  loadGenerationOptionsFromWizard();
  const now = new Date();
  savedAtText.value = `${String(now.getHours()).padStart(2, "0")}:${String(now.getMinutes()).padStart(2, "0")}`;
}

/** 索引未完成的素材（反馈㉓：保存作答与再次检查共用同一拦截口径）。 */
const indexingMaterials = computed(() =>
  materials.value.filter((item) => item.index_status === "pending" || item.index_status === "indexing"),
);
function indexingSummary(items: WizardMaterial[]): string {
  return `${items.length} 份素材仍在索引中（${items
    .slice(0, 3)
    .map((item) => item.original_filename)
    .join("、")}${items.length > 3 ? " 等" : ""}）`;
}

function onSubmitRequirements() {
  if (!wizard.value) return;
  // 索引未完成时保存没有意义：AI 追问轮看不了新素材，必被 409——前置拦截（反馈㉓）
  const indexing = indexingMaterials.value;
  if (indexing.length) {
    Modal.warning({
      title: "新素材还在建立索引",
      content: `有 ${indexingSummary(indexing)}，完成后才能保存并触发 AI 追问。`,
    });
    return;
  }
  // 反馈㉖：首批/新一轮的题即使全用默认值，首次保存也算"有变化"（否则首批直接保存会被当成无变化、
  // 跳过最该做的首次评估，还配上不成立的"与上次保存一致"）
  const wasDirty = saveWillChangeAnswers.value;
  // 必须等保存的 withBusy 结束（busy 清零）后再触发追问轮：autoFollowupRound 内部
  // 也走 withBusy，busy 未清时会被守卫静默跳过（反馈⑱链路一度因此从未生效）
  void withBusy("requirements", saveRequirementsInternal).then((ok) => {
    if (!ok) return;
    followupSkipNotice.value = "";
    if (wasDirty) {
      autoFollowupRound();
      return;
    }
    // 反馈㉔：作答无变化时按设计不烧一次评估计费，但必须告诉用户"没评估"以及手动出口
    // （走到这里=每题都已落库且与本次一致，"与上次保存一致"才成立）
    if (!followupDone.value) {
      followupSkipNotice.value =
        `已保存 ${savedAtText.value}，作答与上次保存一致，本次未触发 AI 评估；需要 AI 复查请点上方「再次检查」。`;
    }
  });
}

/** 进入编写大纲前先把未保存草稿落库（反馈⑰：此前直接跳转会静默丢弃改动）。 */
function onEnterOutline() {
  if (!wizard.value) return;
  // 决策 40/42：字数要求必填，拦截点就在这里（保存作答不拦草稿）；就近提示 + 聚焦输入框
  if (genOptions.word_count == null || genWordCountError.value) {
    genOptionsError.value = genWordCountError.value || "请先填写字数要求";
    focusGenWordInput();
    return;
  }
  // gotoStage 开头有 busy 守卫：必须在保存的 withBusy 结束后再调，
  // 在其回调内直调会被静默跳过（"点击无反应"事故根因）
  void withBusy("requirements", async () => {
    // 反馈㉖：首批全默认值、从未保存过也要落库，否则 Spec 生成看不到任何已确认作答
    if (saveWillChangeAnswers.value || hasUnsavedGenOptions.value) await saveRequirementsInternal();
  }).then((ok) => {
    if (ok) void gotoStage(2);
  });
}

// ---- 应答口径（23 号 O3）+ 口径卡（O4）：AI 建议三态口径，逐条确认后注入大纲/撰写 ----

const capabilityItems = ref<WizardCapabilityItem[]>([]);
const styleCardDraft = ref<WizardStyleCard>({
  company_name: "",
  project_short_name: "",
  self_reference: "我司",
  forbidden_words: [],
  notes: "",
});
/** 禁用词编辑框（逗号/顿号分隔）与数组互转。 */
const forbiddenWordsText = computed({
  get: () => (styleCardDraft.value.forbidden_words || []).join("、"),
  set: (value: string) => {
    styleCardDraft.value.forbidden_words = value
      .split(/[,，、;；\s]+/)
      .map((word) => word.trim())
      .filter(Boolean)
      .slice(0, 12);
  },
});
const STANCE_LABELS: Record<CapabilityStance, string> = {
  existing: "现有已实现",
  build: "本项目建设",
  confirm: "待确认",
};
/** 三态口径悬停短解（2026-11-19 用户反馈：选项含义与选中后果要让用户知道）；完整说明见卡片内展开块。 */
const STANCE_HINTS: Record<CapabilityStance, string> = {
  existing: "正文写「本系统已实现」并须引用素材真实依据；没有依据硬选有虚假应标风险（废标/履约纠纷），机检会持续提示",
  build: "正文写「本项目建设内容」并给出实施与交付安排；中标后即合同义务，需评估实施成本与工期",
  confirm: "正文不写具体能力参数，交稿安全不虚构；带风险的条目开标前必须回来拍板，机检会提示",
};
/** 口径说明展开块（默认收起，一行入口不占屏）。 */
const capHelpExpanded = ref(false);
const CONFIDENCE_LABELS: Record<CapabilityConfidence, string> = {
  high: "高置信",
  medium: "中置信",
  low: "低置信",
};
const CAP_CONFIDENCE_RANK: Record<CapabilityConfidence, number> = { low: 0, medium: 1, high: 2 };

/** 需拍板判定（口径确认项，2026-11-19）：待确认态/低置信/无据 existing/带风险注记。
 * 分区在生成、载入、保存时快照冻结——编辑中改判不挪卡片（点一下 radio 行就跳区会很乱），
 * 下一次 sync（保存回填/重新生成）才重算分区。 */
const capDecisionIdx = ref<Set<number>>(new Set());
const capLowRiskExpanded = ref(false);
function capNeedsDecision(item: WizardCapabilityItem): boolean {
  return (
    item.stance === "confirm" ||
    item.confidence === "low" ||
    (item.stance === "existing" && !item.evidence) ||
    Boolean(item.risk_note)
  );
}
function refreshCapZones() {
  capDecisionIdx.value = new Set(
    capabilityItems.value.map((item, idx) => (capNeedsDecision(item) ? idx : -1)).filter((idx) => idx >= 0),
  );
  capLowRiskExpanded.value = false;
}
/** 需拍板行：风险注记优先、置信度低在前，同序保持 AI 原始重要度序。 */
const capDecisionRows = computed(() =>
  capabilityItems.value
    .map((item, idx) => ({ item, idx }))
    .filter(({ idx }) => capDecisionIdx.value.has(idx))
    .sort((a, b) => {
      const key = (row: { item: WizardCapabilityItem }) =>
        (row.item.risk_note ? 0 : 10) + (CAP_CONFIDENCE_RANK[row.item.confidence || "medium"] ?? 1);
      return key(a) - key(b) || a.idx - b.idx;
    })
    .map(({ item }) => item),
);
const capLowRiskRows = computed(() =>
  capabilityItems.value.filter((_, idx) => !capDecisionIdx.value.has(idx)),
);

/** 复制口径确认问题（贴到微信/钉钉发给确认人，线下拍板后回来改判）。 */
async function copyCapabilityQuestion(item: WizardCapabilityItem) {
  const lines = [`【应标口径确认】${item.title}`];
  if (item.confirm_question) lines.push(item.confirm_question);
  if (item.evidence_needed) lines.push(`需补证据（可改判「现有已实现」）：${item.evidence_needed}`);
  try {
    await navigator.clipboard.writeText(lines.join("\n"));
    pushLog("ok", "确认问题已复制——可粘贴到微信/钉钉发给确认人");
  } catch (error) {
    pageError.value = friendlyError(error, "复制失败，请手动选择文本复制");
  }
}

/** 把已存 requirements 里的口径数据同步进本地编辑态（进入阶段/生成后调用）。 */
function syncCapabilityFromWizard() {
  const requirements = wizard.value?.requirements || null;
  const stored = requirements?.capability_map;
  capabilityItems.value = Array.isArray(stored)
    ? stored.map((item) => ({ ...item, stance: item.stance || "confirm" }))
    : [];
  const card = requirements?.style_card;
  styleCardDraft.value = card
    ? { ...card, forbidden_words: [...(card.forbidden_words || [])] }
    : { company_name: "", project_short_name: "", self_reference: "我司", forbidden_words: [], notes: "" };
  refreshCapZones();
}

/** 已保存并注入下游（confirmed 条目存在）——展示「已保存」提示的依据。 */
const capabilitySaved = computed(() => {
  const stored = wizard.value?.requirements?.capability_map;
  return Array.isArray(stored) && stored.some((item) => item.confirmed);
});

function onGenerateCapability() {
  if (!wizard.value || busy.value) return;
  const run = () =>
    void withBusy("capability", async () => {
      // 同步接口：返回的 wizard 已带最新建议——必须回填，否则本地还是旧 requirements、
      // 选项列表不显示（2026-10-24 用户反馈：要点进后续阶段再跳回才看到）
      wizard.value = await apiGenerateCapability(wizard.value!.id);
      syncCapabilityFromWizard();
      pushLog("ok", "AI 口径建议已生成——逐条确认后点「保存口径」");
    });
  if (capabilityItems.value.length) {
    Modal.confirm({
      title: "重新生成口径建议？",
      content: "会覆盖当前列表里未保存的改动（已保存的口径在重新生成并保存前不受影响）。",
      okText: "重新生成",
      cancelText: "取消",
      onOk: run,
    });
    return;
  }
  run();
}

function onSaveCapability() {
  if (!wizard.value || busy.value || !capabilityItems.value.length) return;
  void withBusy("capabilitySave", async () => {
    // 回填保存后的 wizard（含 spec_stale 等最新状态）
    wizard.value = await apiSaveCapability(wizard.value!.id, {
      items: capabilityItems.value.map((item) => ({
        title: item.title,
        requirement: item.requirement || "",
        stance: item.stance,
        evidence: item.evidence || "",
        // 决策包随保存透传——丢了会让已拍板卡片退回裸三态（后端归一同样透传）
        confidence: item.confidence || "medium",
        confirm_question: item.confirm_question || "",
        confirm_owner: item.confirm_owner || "",
        evidence_needed: item.evidence_needed || "",
        risk_note: item.risk_note || "",
        note: item.note || "",
      })),
      style_card: styleCardDraft.value,
    });
    syncCapabilityFromWizard();
    pushLog("ok", "应答口径已保存——将注入大纲与章节撰写；已生成的大纲会标记为基于旧需求");
  });
}

// ---- 补充素材 + 再次检查（反馈⑭）：就地上传；触发的问题关闭，其余问答保留 ----

const supplementInput = ref<HTMLInputElement | null>(null);
const supplementForQuestion = ref(""); // 本次上传触发的问题 id（空 = 阶段级入口，不关闭问题）
const supplementInfo = ref("");
const supplementMaterialIds = ref<string[]>([]); // 本次会话补充上传的素材 id（反馈⑮：就地显示索引进展）
const supplementBindings = ref<Record<string, string[]>>({}); // 问题 id → 本次会话为该问题补充的素材 id（反馈⑲：进度就地显示在问题卡下方）
const reqActionError = ref(""); // 就近展示（页顶 pageError 在任务面板里易滚出视野，反馈⑨教训）

/** 素材「部分索引」说明（33 号 §1.3）：索引到单素材上限即停，其后内容未参与生成。
 *  后端零迁移——index_status 仍是 indexed，只把说明写进 index_error，并以固定前缀开头
 *  （与后端 MATERIAL_TRUNCATED_PREFIX 一致）；其余 index_error（解析/索引失败）不走此判定。 */
const MATERIAL_TRUNCATED_PREFIX = "已索引前";

function materialTruncationNote(item: WizardMaterial): string | null {
  const message = String(item.index_error || "").trim();
  return item.index_status === "indexed" && message.startsWith(MATERIAL_TRUNCATED_PREFIX)
    ? message
    : null;
}

function materialTruncationHint(item: WizardMaterial): string {
  return `${materialTruncationNote(item) || ""}；建议拆分后分批上传（如按单位工程/章节拆成多份），让全部内容都进入索引。`;
}

/** 素材行状态灯（替代 Tag 色块）：解析/索引中呼吸，失败红，已索引绿，部分索引橙。 */
function materialStatus(item: WizardMaterial): { tone: "running" | "waiting" | "done" | "error" | "todo"; text: string } {
  if (item.doc_status === "pending" || item.doc_status === "parsing") {
    return { tone: "running", text: item.doc_status === "pending" ? "排队解析" : "解析中" };
  }
  if (item.index_status === "indexing") return { tone: "running", text: "AI 索引中" };
  if (item.index_status === "pending") return { tone: "waiting", text: "排队索引" };
  if (item.index_status === "indexed") {
    if (materialTruncationNote(item)) return { tone: "todo", text: "部分索引" };
    return { tone: "done", text: item.chunk_count ? `已索引（${item.chunk_count} 段）` : "已索引" };
  }
  return { tone: "error", text: "索引失败" };
}

/** 招标文件行状态灯：扫描件解析分钟级，呼吸灯表「在推进」。 */
function tenderDocStatus(doc: Document): { tone: "running" | "done" | "error"; text: string } {
  if (doc.status === "parsed") return { tone: "done", text: "解析完成" };
  if (doc.status === "failed") return { tone: "error", text: "解析失败" };
  return { tone: "running", text: doc.status === "pending" ? "排队解析" : "解析中" };
}

// 就地进展面板条目 = 本次补充的素材 ∪ 任何仍在解析/索引的在途素材（含从素材准备阶段带来的，刷新页面也不丢）。
// 问题级补充的素材排除在外，改在对应问题卡下方显示（反馈⑲）。
const supplementProgressItems = computed<WizardMaterial[]>(() => {
  const boundIds = new Set<string>();
  for (const ids of Object.values(supplementBindings.value)) {
    for (const id of ids) boundIds.add(id);
  }
  const byId = new Map<string, WizardMaterial>();
  for (const item of materials.value) {
    if (boundIds.has(item.id)) continue;
    if (
      item.doc_status === "pending" ||
      item.doc_status === "parsing" ||
      item.index_status === "pending" ||
      item.index_status === "indexing"
    ) {
      byId.set(item.id, item);
    }
  }
  for (const id of supplementMaterialIds.value) {
    if (boundIds.has(id)) continue;
    const item = materials.value.find((entry) => entry.id === id);
    if (item) byId.set(id, item);
  }
  const ordered: WizardMaterial[] = [];
  for (const id of supplementMaterialIds.value) {
    const item = byId.get(id);
    if (item) {
      ordered.push(item);
      byId.delete(id);
    }
  }
  ordered.push(...byId.values());
  return ordered;
});
const supplementAllIndexed = computed(
  () =>
    supplementProgressItems.value.length > 0 &&
    supplementProgressItems.value.every((item) => item.index_status === "indexed"),
);
const supplementHasFailed = computed(() => supplementProgressItems.value.some((item) => item.index_status === "failed"));

// 问题级补充素材的就地进展（反馈⑲）：绑定只存在于本会话内存中，刷新后问题卡仅退回文字提示。
const questionSupplementMap = computed<Record<string, WizardMaterial[]>>(() => {
  const map: Record<string, WizardMaterial[]> = {};
  for (const [questionId, ids] of Object.entries(supplementBindings.value)) {
    map[questionId] = ids
      .map((id) => materials.value.find((entry) => entry.id === id))
      .filter((item): item is WizardMaterial => Boolean(item));
  }
  return map;
});
function qSupplementItems(questionId: string): WizardMaterial[] {
  return questionSupplementMap.value[questionId] || [];
}
function qSupplementAllIndexed(questionId: string): boolean {
  const items = qSupplementItems(questionId);
  return items.length > 0 && items.every((item) => item.index_status === "indexed");
}
function qSupplementHasFailed(questionId: string): boolean {
  return qSupplementItems(questionId).some((item) => item.index_status === "failed");
}

function pickSupplementMaterials(questionId: string | null) {
  if (!wizard.value || busy.value) return;
  supplementForQuestion.value = questionId || "";
  supplementInput.value?.click();
}

function onSupplementFilesChange(event: Event) {
  const input = event.target as HTMLInputElement;
  const files = Array.from(input.files || []);
  input.value = "";
  if (!files.length || !wizard.value) return;
  // 旧版 .doc/.xls 拦截：与素材准备阶段同口径，出队提示、其余继续
  const { accepted, warnings } = partitionLegacyFiles(files);
  if (warnings.length) {
    Modal.warning({
      title: "已跳过旧版格式文件",
      content: warnings.join(""),
    });
  }
  if (!accepted.length) return;
  const targetQuestion = supplementForQuestion.value
    ? questionnaire.value.find((item) => item.id === supplementForQuestion.value) || null
    : null;
  void withBusy("supplement", async () => {
    reqActionError.value = "";
    try {
      // 上传前预估确认（决策 17a），与素材准备阶段同口径
      const estimate = await estimateIndexCost(
        accepted.reduce((sum, file) => sum + file.size, 0),
      ).catch(() => null);
      let costText = "按实际用量计费";
      if (estimate) {
        costText = `预计索引消耗约 ${(estimate.estimated_tokens / 1000).toFixed(1)} 千 token`;
        if (estimate.estimated_points != null) costText += `（约 ${estimate.estimated_points} 积分）`;
      }
      const confirmed = await new Promise<boolean>((resolve) => {
        Modal.confirm({
          title: "确认补充素材？",
          content: `${
            targetQuestion ? "上传后该问题关闭，其余问题与作答保留。" : "上传后素材自动建立索引。"
          }已选 ${accepted.length} 份素材，${costText}（费用计入账户）。索引完成后点「再次检查」，AI 将基于新素材发起下一轮提问。`,
          okText: "上传并索引",
          cancelText: "取消",
          onOk: () => resolve(true),
          onCancel: () => resolve(false),
        });
      });
      if (!confirmed) return;
      const outcome = await uploadMaterialsResilient(accepted, null);
      const createdIds = outcome.uploaded.map((item) => item.id);
      supplementMaterialIds.value.push(...createdIds);
      if (targetQuestion) {
        if (createdIds.length) {
          supplementBindings.value = {
            ...supplementBindings.value,
            [targetQuestion.id]: [...(supplementBindings.value[targetQuestion.id] || []), ...createdIds],
          };
          const draft = ensureAnswerDraft(targetQuestion);
          draft.action = "supplemented";
          draft.answer = "";
        }
      } else if (outcome.uploaded.length) {
        supplementInfo.value = outcome.uploaded.map((item) => item.original_filename).join("、");
      }
      // 与素材准备阶段同口径：已成功的素材必须显示，刷新与轮询不再被单份失败跳过
      await Promise.all([refreshWizard(), loadMaterials()]);
      startMaterialPoll();
      const failNote = outcome.abortedReason
        ? outcome.abortedReason
        : outcome.failed.length
          ? `已上传 ${outcome.uploaded.length}/${accepted.length} 份，失败 ${outcome.failed.length} 份（可稍后重试）：${outcome.failed.map((item) => item.name).join("、")}`
          : "";
      if (failNote) reqActionError.value = failNote;
    } catch (error) {
      reqActionError.value = friendlyError(error, "补充素材失败，请稍后重试");
    }
  });
}

function onRecheck() {
  if (!wizard.value) return;
  if (!tenderReady.value) {
    pageError.value = "招标文件尚未解析完成，请稍候";
    return;
  }
  const indexing = indexingMaterials.value;
  if (indexing.length) {
    Modal.warning({
      title: "新素材还在建立索引",
      content: `有 ${indexingSummary(indexing)}，完成后才能再次检查。`,
    });
    return;
  }
  void withBusy("recheck", async () => {
    reqActionError.value = "";
    followupSkipNotice.value = "";
    try {
      await saveRequirementsInternal(); // 先保存现有需求（含"已补充素材"状态）
      wizard.value = await generateQuestionnaireRound(wizard.value!.id);
      questionnaire.value = wizard.value.questionnaire?.questions || [];
      for (const question of questionnaire.value) ensureAnswerDraft(question);
      supplementInfo.value = "";
    } catch (error) {
      reqActionError.value = friendlyError(error, "再次检查失败，请稍后重试");
    }
  });
}

// ---- 多轮追问（决策 32：追问侧栏；主动追问统一到问卷轮，反馈⑱）----

const supplementalCount = computed(() => {
  const requirements = wizard.value?.requirements as { supplementals?: unknown[] } | null;
  return Array.isArray(requirements?.supplementals) ? requirements!.supplementals!.length : 0;
});
const qaQuestion = ref("");
// 问答历史（决策 43）：服务端 wizard.qa_history 持久化，时序正序（最旧在上、最新在下），聊天式布局
const qaHistory = ref<WizardQaHistoryItem[]>([]);
const qaThreadEl = ref<HTMLElement | null>(null);

function loadQaHistoryFromWizard() {
  const saved = wizard.value?.qa_history;
  if (!Array.isArray(saved)) return; // 老后端无该字段时保留本地列表
  qaHistory.value = saved.map((item) => ({ ...item, adopted: Boolean(item.adopted) }));
}

async function scrollQaThreadToBottom() {
  await nextTick();
  const el = qaThreadEl.value;
  if (el) el.scrollTop = el.scrollHeight;
}

function formatQaTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

/** 追问状态（questionnaire.followup）：AI 是否确认需求充分、已用自动轮数。 */
const followupState = computed(() => wizard.value?.questionnaire?.followup || null);
const followupDone = computed(() => followupState.value?.status === "done");

/** 保存作答后自动追问（反馈⑮⑱）：AI 判断是否需要新一轮；done/达上限/满待答时不触发（跳过原因就近明示，反馈㉔）。 */
function autoFollowupRound() {
  const current = wizard.value;
  if (!current || followupDone.value) return;
  const closed = new Set(["answered", "adopted", "skipped"]);
  const openCount = questionnaire.value.filter((question) => {
    const saved = savedAnswerFor(question.id);
    return !(saved?.action && closed.has(saved.action));
  }).length;
  if (openCount >= 20) {
    // 待答已满，后端也会拒，不白跑一次计费评估
    followupSkipNotice.value = "已保存。待答问题已满 20 题，本次未触发 AI 评估；请先作答、采纳或跳过部分问题。";
    return;
  }
  const indexing = materials.value.some(
    (item) => item.index_status === "pending" || item.index_status === "indexing",
  );
  if (indexing) return; // 新素材还在索引，AI 看不到：静默跳过，索引完成后由「再次检查」触发
  void withBusy("followupRound", async () => {
    try {
      wizard.value = await generateQuestionnaireRound(current.id, "auto");
      questionnaire.value = wizard.value.questionnaire?.questions || [];
      for (const question of questionnaire.value) ensureAnswerDraft(question);
    } catch (error) {
      // 400=AI 已确认充分/达最大自动轮数/待答已满：不是故障，就近说明为何没评估；409=素材还在索引：静默
      const status = (error as { status?: number }).status;
      if (status === 400) {
        followupSkipNotice.value = `已保存。${friendlyError(error, "本次未触发 AI 评估")}`;
      } else if (status !== 409) {
        reqActionError.value = friendlyError(error, "自动追问未完成，可点「再次检查」手动触发");
      }
    }
  });
}

function onAskQuestion() {
  if (!wizard.value || !qaQuestion.value.trim()) return;
  void withBusy("qaAsk", async () => {
    const question = qaQuestion.value.trim();
    void scrollQaThreadToBottom(); // 「正在作答」占位出现在线程底部，先滚过去
    const result = await apiAskQuestion(wizard.value!.id, question);
    qaHistory.value.push({
      question,
      answer: result.answer,
      created_at: new Date().toISOString(),
      adopted: false,
    });
    qaQuestion.value = "";
    void scrollQaThreadToBottom();
  });
}

// 追问侧栏「采纳并入需求」的出错原因就近显示（33 号 §5.1：生产 43 次 POST /qa/adopt 400——
// 问卷没保存就点采纳，报错却经 withBusy 跑到页顶、在窄任务面板里被挤出视野，6317157b 因此流失）
const qaActionError = ref("");

/** 问卷是否已保存过（与后端 /qa/adopt 的 400 条件一致：requirements 为空＝没保存过作答）。 */
const questionnaireSaved = computed(() => wizard.value?.requirements != null);
// 作答一保存成功，「请先保存作答」的就近提示即过时，立即撤掉
watch(questionnaireSaved, (saved) => {
  if (saved) qaActionError.value = "";
});

function onAdoptQaAnswer(item: WizardQaHistoryItem) {
  if (!wizard.value || item.adopted) return;
  // 前置校验：没保存过作答时后端必 400——就近提示、不发请求
  if (!questionnaireSaved.value) {
    qaActionError.value = "请先保存作答：上方「生成要求/问卷」区点「保存作答」后，再来采纳这条问答。";
    return;
  }
  qaActionError.value = "";
  void withBusy("qaAdopt", async () => {
    try {
      wizard.value = await apiAdoptAnswer(wizard.value!.id, item.question, item.answer);
    } catch (error) {
      // 采纳失败就近显示（含「请先保存作答」类的 400），不再只依赖页顶 pageError
      qaActionError.value = friendlyError(error, "采纳失败，请稍后重试");
      throw error;
    }
    item.adopted = true;
    loadQaHistoryFromWizard(); // 服务端已同步置 adopted，以其为准（刷新后一致）
  });
}

// =============================================================== 阶段 3：编写大纲

interface EditableSpecNode extends WizardSpecNode {
  _uid: number; // 前端折叠/详情展开状态键，保存时不提交（payload 逐字段映射）
}
let specUidSeed = 0;

const specNodes = ref<EditableSpecNode[]>([]);
const specDirty = ref(false);
const reviseInstruction = ref("");
const collapsedUids = ref<Set<number>>(new Set());
const openDetailUid = ref<number | null>(null);
// 大纲区动作的出错原因就近显示（页顶 pageError 在窄任务面板里常滚出视野，反馈⑨教训）：
// 保存/生成/AI 修改出错显示在工具栏下，确认大纲出错显示在「下一步」按钮上方
const specActionError = ref("");
const specErrorAt = ref<"toolbar" | "actions">("toolbar");
// 生成/AI 修改的响应带回的超上限取舍说明（不落库，下一次大纲操作时清掉）
const specNotice = ref("");
const specAtLimit = computed(() => specNodes.value.length >= OUTLINE_MAX_NODES);
const specLimitHint = `大纲最多 ${OUTLINE_MAX_NODES} 个章节（含子章节），请先删除或合并现有章节`;

/** 「加子章」置灰的原因；空串=可加（已满额或已到最深层级）。 */
function addChildDisabledReason(level: number): string {
  return level >= SPEC_LEVEL_MAX ? `目录最多 ${SPEC_LEVEL_MAX} 级` : specAtLimit.value ? specLimitHint : "";
}

const canConfirmSpec = computed(() =>
  Boolean(specNodes.value.length && !wizard.value?.spec_stale),
);

/** 大纲的可写篇幅（2026-12-09 生产复盘：父章节只写章首导语，按导语上限计；此前把它们的完整预算也
 * 算进去，工具栏显示的规划字数比能写出来的多两到四成）。口径与后端 writable_plan_words 一致。 */
const specTotalWords = computed(() => writablePlanWords(specNodes.value));

// 生成要求在大纲阶段的读法（决策 40/41）：字数目标只做对齐提示不硬拦；不配图时隐藏图表编辑入口
const specWordTarget = computed(() => savedGenerationOptions()?.word_count ?? null);
/** 可写篇幅偏离字数要求 ±20% 时的提示（不硬拦）：返回偏离比例，在区间内为 null。 */
const specWordOffTarget = computed(() => {
  const target = specWordTarget.value;
  const planned = specTotalWords.value;
  if (!target || !planned) return null;
  const ratio = planned / target;
  return ratio < 0.8 || ratio > 1.2 ? ratio : null;
});
const specWordOffTargetHint = computed(() => {
  const ratio = specWordOffTarget.value;
  const target = specWordTarget.value;
  if (ratio == null || !target) return "";
  const planned = formatWordCount(specTotalWords.value);
  const range = `${formatWordCount(target * 0.8)}～${formatWordCount(target * 1.2)}`;
  return ratio < 1
    ? `预计成稿约 ${planned}，低于字数要求（目标 ${formatWordCount(target)}，允许 ${range}）。含子章节的章节只写一段章首导语，篇幅很短；可以增加正文小节，或调高正文小节的段落数、每段字数。`
    : `预计成稿约 ${planned}，高于字数要求（目标 ${formatWordCount(target)}，允许 ${range}）。可以调低正文小节的段落数、每段字数，或减少章节。`;
});
/** 大纲某一行是否含子章节（紧随其后的节点层级更深）。 */
function specRowIsParent(index: number): boolean {
  const node = specNodes.value[index];
  return !!node && (specNodes.value[index + 1]?.level ?? 0) > node.level;
}
// 2026-10-23 商务屏蔽：范围固定技术部分（存量 business 已被后端收敛，不展示）
const specScopeLabel = computed(() => "技术部分");
const specChartsEnabled = computed(() => savedGenerationOptions()?.charts !== false);

interface SpecTreeItem {
  uid: number;
  index: number;
  displayId: string;
  node: EditableSpecNode;
  children: SpecTreeItem[];
}

interface SpecRow {
  uid: number;
  index: number;
  displayId: string;
  node: EditableSpecNode;
  hasChildren: boolean;
  guides: Array<"line" | "blank" | "elbow-mid" | "elbow-last">;
}

/** 扁平 spec → 树；displayId 按位置实时编号，层级跳变按父级+1 平滑（与后端 _smooth_levels 同口径）。 */
const specTree = computed<SpecTreeItem[]>(() => {
  const items: SpecTreeItem[] = [];
  const stack: SpecTreeItem[] = [];
  const counters: number[] = [];
  let prevLevel = 0;
  specNodes.value.forEach((node, index) => {
    const raw = Math.max(1, Math.floor(node.level || 1));
    const level = raw > prevLevel + 1 ? prevLevel + 1 : raw;
    prevLevel = level;
    counters.length = level;
    counters[level - 1] = (counters[level - 1] || 0) + 1;
    while (stack.length >= level) stack.pop();
    const item: SpecTreeItem = { uid: node._uid, index, displayId: counters.join("."), node, children: [] };
    if (stack.length) stack[stack.length - 1].children.push(item);
    else items.push(item);
    stack.push(item);
  });
  return items;
});

/** 可见树行（折叠的子树整支隐藏）；guides 描述每行左侧的层级导线。 */
const specRows = computed<SpecRow[]>(() => {
  const out: SpecRow[] = [];
  const walk = (list: SpecTreeItem[], prefix: SpecRow["guides"]) => {
    list.forEach((item, i) => {
      const isLast = i === list.length - 1;
      const elbow = isLast ? "elbow-last" : "elbow-mid";
      out.push({
        uid: item.uid,
        index: item.index,
        displayId: item.displayId,
        node: item.node,
        hasChildren: item.children.length > 0,
        // 根级不画肘形连接线（无父可连），子级在祖先导线后接自己的 ├─/└─
        guides: prefix.length ? [...prefix, elbow] : [],
      });
      if (item.children.length && !collapsedUids.value.has(item.uid)) {
        walk(item.children, [...prefix, isLast ? "blank" : "line"]);
      }
    });
  };
  walk(specTree.value, []);
  return out;
});

function loadSpecFromWizard() {
  specNodes.value = (wizard.value?.spec || []).map((node) => ({
    ...node,
    charts: node.charts ? node.charts.map((chart) => ({ ...chart })) : null,
    _uid: (specUidSeed += 1),
  }));
  collapsedUids.value = new Set();
  openDetailUid.value = null;
  specDirty.value = false;
}

function markSpecDirty() {
  specDirty.value = true;
}

function toggleCollapse(uid: number) {
  const next = new Set(collapsedUids.value);
  if (!next.delete(uid)) next.add(uid);
  collapsedUids.value = next;
}

function setAllCollapsed(collapsed: boolean) {
  collapsedUids.value = collapsed
    ? new Set(specTree.value.filter((item) => item.children.length).map((item) => item.uid))
    : new Set();
}

function toggleDetail(uid: number) {
  openDetailUid.value = openDetailUid.value === uid ? null : uid;
}

function addNode(afterIndex: number, level: number) {
  if (specAtLimit.value) return;
  const node: EditableSpecNode = {
    node_id: "",
    title: "新章节",
    // 「加子章」可能超出后端允许的最深层级（按钮已置灰，这里兜底）
    level: Math.min(SPEC_LEVEL_MAX, Math.max(1, level)),
    summary: "",
    article_count: 2,
    text_count: 400,
    charts: null,
    _uid: (specUidSeed += 1),
  };
  specNodes.value.splice(afterIndex + 1, 0, node);
  openDetailUid.value = node._uid;
  markSpecDirty();
}

/** 段落数/每段字数失焦时收进后端允许的范围（越界的值保存会被拒）。用 blur 而非 change：
 *  v-model.number 自己监听 change，同一个事件里钳制会被它写回原值。 */
function clampSpecCount(
  node: WizardSpecNode,
  field: "article_count" | "text_count",
  min: number,
  max: number,
) {
  const numeric = Number(node[field]);
  const clamped = Number.isFinite(numeric) ? Math.min(max, Math.max(min, Math.round(numeric))) : min;
  if (node[field] !== clamped) {
    node[field] = clamped;
    markSpecDirty();
  }
}

/** 删除整个子树（父章连子章一起删，避免旧实现残留深层级子章挂错父级）。 */
function removeNode(index: number) {
  const end = subtreeEndOf(index);
  const count = end - index + 1;
  const doRemove = () => {
    specNodes.value.splice(index, count);
    markSpecDirty();
  };
  if (count <= 1) {
    doRemove();
    return;
  }
  Modal.confirm({
    title: "删除章节及其子章节？",
    content: `「${specNodes.value[index].title}」下还有 ${count - 1} 个子章节，将一并删除。`,
    okText: "删除",
    okType: "danger",
    cancelText: "取消",
    onOk: () => doRemove(),
  });
}

/** ↑/↓：与上/下一个同级章节整体交换位置（整棵子树随行）。 */
function moveNode(index: number, delta: number) {
  const parent = parentIndexOf(index);
  const end = subtreeEndOf(index);
  const size = end - index + 1;
  if (delta < 0) {
    let sibling = -1;
    for (let i = index - 1; i >= 0; i -= 1) {
      const p = parentIndexOf(i);
      if (p === parent) {
        sibling = i;
        break;
      }
      if (parent >= 0 && p < parent) break;
    }
    if (sibling < 0) return;
    const block = specNodes.value.splice(index, size);
    specNodes.value.splice(sibling, 0, ...block);
  } else {
    let sibling = -1;
    for (let i = end + 1; i < specNodes.value.length; i += 1) {
      if (parentIndexOf(i) === parent) {
        sibling = i;
        break;
      }
    }
    if (sibling < 0) return;
    const siblingEnd = subtreeEndOf(sibling);
    const block = specNodes.value.splice(index, size);
    specNodes.value.splice(siblingEnd - size + 1, 0, ...block);
  }
  markSpecDirty();
}

// ---- 拖拽排序（§4.2：同级章节拖拽；跨级移动不在 M1）----
let dragIndex = -1;
const dragOverIndex = ref(-1);
const dragOverPos = ref<"before" | "after">("before");

/** 节点的父节点下标（最近的更浅层级节点；顶级返回 -1）。 */
function parentIndexOf(index: number): number {
  const level = specNodes.value[index].level;
  if (level <= 1) return -1;
  for (let i = index - 1; i >= 0; i -= 1) {
    if (specNodes.value[i].level < level) return i;
  }
  return -1;
}

/** 节点子树的最后一个下标（含自身）。 */
function subtreeEndOf(index: number): number {
  const level = specNodes.value[index].level;
  let end = index;
  for (let i = index + 1; i < specNodes.value.length && specNodes.value[i].level > level; i += 1) {
    end = i;
  }
  return end;
}

function onSpecDragStart(index: number, event: DragEvent) {
  dragIndex = index;
  if (event.dataTransfer) {
    event.dataTransfer.setData("text/plain", String(index)); // Firefox 需 setData 才触发拖拽
    event.dataTransfer.effectAllowed = "move";
  }
}

function onSpecDragOver(targetIndex: number, event: DragEvent) {
  if (dragIndex < 0 || dragIndex === targetIndex) return;
  if (parentIndexOf(dragIndex) !== parentIndexOf(targetIndex)) return; // 仅同级
  event.preventDefault();
  if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
  const rect = (event.currentTarget as HTMLElement).getBoundingClientRect();
  dragOverPos.value = event.clientY < rect.top + rect.height / 2 ? "before" : "after";
  dragOverIndex.value = targetIndex;
}

function onSpecDragLeave() {
  dragOverIndex.value = -1;
}

function onSpecDrop(targetIndex: number, event: DragEvent) {
  const from = dragIndex;
  dragIndex = -1;
  dragOverIndex.value = -1;
  event.preventDefault();
  if (from < 0 || from === targetIndex) return;
  if (parentIndexOf(from) !== parentIndexOf(targetIndex)) return;
  const rect = (event.currentTarget as HTMLElement).getBoundingClientRect();
  const before = event.clientY < rect.top + rect.height / 2;
  // 「拖到下半区」= 放到目标节点子树之后（仍与其同级）
  let insertAt = before ? targetIndex : subtreeEndOf(targetIndex) + 1;
  const [moved] = specNodes.value.splice(from, 1);
  if (from < insertAt) insertAt -= 1;
  specNodes.value.splice(insertAt, 0, moved);
  markSpecDirty();
}

function addChart(node: WizardSpecNode) {
  if (!node.charts) node.charts = [];
  if (node.charts.length >= SPEC_CHARTS_MAX) return; // 每章图表上限（按钮已置灰，这里兜底）
  node.charts.push({ type: "table", title: "新图表", points: "" });
  markSpecDirty();
}

/** 大纲区动作统一入口：清掉上一次的就近提示；出错时把原因在大纲按钮旁再显示一份。 */
async function runSpecAction(
  name: string,
  errorAt: "toolbar" | "actions",
  action: () => Promise<void>,
): Promise<void> {
  specActionError.value = "";
  specErrorAt.value = errorAt;
  pageError.value = "";
  const completed = await withBusy(name, action);
  if (!completed) specActionError.value = pageError.value;
}

function onGenerateSpec() {
  if (!wizard.value) return;
  if (wizard.value.requirements === null) {
    specActionError.value = "请先完成需求确认（保存 AI 提问的回答）";
    specErrorAt.value = "toolbar";
    pageError.value = specActionError.value;
    return;
  }
  specNotice.value = "";
  void runSpecAction("spec", "toolbar", async () => {
    // 目录层数随生成就地提交（2026-11-19）：步骤三 chip 选择合并落库进生成要求，本轮即生效
    wizard.value = await generateSpec(wizard.value!.id, genOptions.outline_depth);
    // 章节超上限被取舍时，后端会说明去掉了哪些章节
    specNotice.value = wizard.value.spec_notice || "";
    loadSpecFromWizard();
    loadGenerationOptionsFromWizard();
  });
}

function onReviseSpec() {
  if (!wizard.value || !reviseInstruction.value.trim()) return;
  // busy 名与生成区分开：状态条文案随动作而定（生成=编排结构，修订=按指令改结构）
  void runSpecAction("specRevise", "toolbar", async () => {
    wizard.value = await apiReviseSpec(wizard.value!.id, reviseInstruction.value.trim());
    specNotice.value = wizard.value.spec_notice || "";
    loadSpecFromWizard();
    reviseInstruction.value = "";
  });
}

function onRollbackSpec() {
  if (!wizard.value) return;
  void runSpecAction("spec", "toolbar", async () => {
    wizard.value = await apiRollbackSpec(wizard.value!.id);
    specNotice.value = "";
    loadSpecFromWizard();
  });
}

/** 保存载荷：逐字段映射（_uid 等前端状态不提交）。 */
function buildSpecPayload(): WizardSpecNode[] {
  return specNodes.value.map((node) => ({
    title: node.title,
    level: node.level,
    summary: node.summary || null,
    article_count: node.article_count || 2,
    text_count: node.text_count || 400,
    charts: node.charts,
  })) as WizardSpecNode[];
}

function onSaveSpec() {
  if (!wizard.value || !specNodes.value.length) return;
  void runSpecAction("spec", "toolbar", async () => {
    await onSaveSpecInner();
  });
}

function onConfirmSpec() {
  if (!wizard.value) return;
  void runSpecAction("spec", "actions", async () => {
    if (specDirty.value) await onSaveSpecInner();
    wizard.value = await confirmSpec(wizard.value!.id);
    wizard.value = await updateWizardStage(wizard.value!.id, "writing");
  });
}

async function onSaveSpecInner() {
  wizard.value = await apiSaveSpec(wizard.value!.id, buildSpecPayload());
  specNotice.value = ""; // 手工保存不做取舍，上一次的取舍说明不再适用
  loadSpecFromWizard();
}

// =============================================================== 阶段 4：逐章撰写

// 2026-10-24 用户反馈（第二次）：步骤四固定「审读后统一写入」——全文生成 → AI 审读优化 → 统一写入 Word，
// 不再提供写入模式选择（writeMode 仅作内部态保留恒为 review，兼容既有分支引用）
const writeMode = ref<"review" | "auto" | "confirm">("review");
const selectedNodes = ref<Set<string>>(new Set());
const taskId = ref("");
const task = ref<WizardWritingTask | null>(null);
const sections = ref<WizardSection[]>([]);
const eventLog = ref<{ time: string; text: string; kind: "info" | "ok" | "error" }[]>([]);
const awaitingWrite = ref<string[]>([]); // 逐章确认模式待写入队列（node_id 顺序）
const writingNode = ref("");
const writeError = ref("");
const anchorLost = ref(false); // 插入锚点失效（书签被删/文档结构变化）→ 显示「重新定位插入点」
// 2026-12-08 生产工单：任务取消/失败后没有任何入口再发起撰写（「开始撰写」只在从无任务时出现，
// 失败/没轮到的章节也没有动作）——已结束的任务保留上下文，阶段 4 改回章节勾选树，默认只勾未生成的章节
const repicking = ref(false);
// 章节清单回填完成前不算「还有几章未生成」（否则刚进页面会先闪一下「重新撰写章节」）
const sectionsReady = ref(false);
/** 写入过 Word 的章节（节点级、跨任务）：章节重写后行状态回到「待写入」，但 Word 里的旧章还在——
 * 「替换 Word 中本章」是否可用不能只看当前还有没有 written 行（只写过一章就重写它时 writtenCount 归零）。
 * 「移除全部 AI 内容」与切换向导时清空。 */
const writtenInWord = ref<Set<string>>(new Set());
const taskRunning = computed(() =>
  Boolean(task.value && !["completed", "failed", "cancelled"].includes(task.value.status)),
);
let streamController: AbortController | null = null;
let taskPollTimer: ReturnType<typeof setInterval> | null = null;
const logScrollRef = ref<HTMLElement | null>(null);

watch(
  () => eventLog.value.length,
  async () => {
    await nextTick();
    const el = logScrollRef.value;
    if (el) el.scrollTop = el.scrollHeight;
  },
);

function pushLog(kind: "info" | "ok" | "error", text: string) {
  eventLog.value.push({ time: new Date().toLocaleTimeString("zh-CN", { hour12: false }), text, kind });
  if (eventLog.value.length > 200) eventLog.value.splice(0, eventLog.value.length - 200);
}

function displayTitle(nodeId: string, title: string | null | undefined): string {
  const raw = String(title || "").trim();
  const stripped = raw.replace(/^\d+(?:\.\d+)*(?:[\s、:：\-—]+|\.\s+)/, "").trim();
  return stripped || raw || nodeId;
}

function nodeSortKey(nodeId: string): number[] {
  return String(nodeId || "")
    .split(".")
    .map((chunk) => {
      const value = Number.parseInt(chunk, 10);
      return Number.isFinite(value) ? value : Number.MAX_SAFE_INTEGER;
    });
}

const sortedSections = computed(() =>
  [...sections.value].sort((a, b) => {
    const ka = nodeSortKey(a.node_id);
    const kb = nodeSortKey(b.node_id);
    for (let i = 0; i < Math.max(ka.length, kb.length); i += 1) {
      const diff = (ka[i] ?? 0) - (kb[i] ?? 0);
      if (diff) return diff;
    }
    return 0;
  }),
);

function upsertSection(meta: Partial<WizardSection> & { node_id: string }) {
  const index = sections.value.findIndex((item) => item.node_id === meta.node_id);
  if (index >= 0) sections.value[index] = { ...sections.value[index], ...meta } as WizardSection;
  else {
    sections.value.push({
      title: meta.node_id,
      status: "pending",
      attempts: 0,
      ...meta,
    } as WizardSection);
  }
  if (meta.status === "written") writtenInWord.value.add(meta.node_id);
}

/** 章节行所属任务 id（跨任务底座章指向其源任务——
 * 取内容/标记 written/替换 Word 必须用行级 id，用当前任务 id 会 404）。 */
function sectionTaskId(nodeId: string): string {
  const row = sections.value.find((item) => item.node_id === nodeId);
  return row?.task_id || taskId.value || "";
}

function specNodeIds(): string[] {
  return (wizard.value?.spec || []).map((node) => node.node_id);
}

/** 当前大纲里还没有生成内容的章节（跨任务口径：任一任务生成过即算有）——任务取消/失败、
 * 个别章节失败、确认大纲后没勾选的章节都落在这里，「继续撰写」据此默认勾选。 */
const unfinishedNodes = computed(() => {
  const hasContent = new Set(
    sections.value
      .filter((item) => item.status === "generated" || item.status === "written")
      .map((item) => item.node_id),
  );
  return specNodeIds().filter((id) => !hasContent.has(id));
});

// ---- 撰写页章节选择（决策 44）：真树 + 三态级联；「默认全选」显式物化全部 id（消灭"空集合=全选"隐式语义，09-09 缺陷 7 前科） ----

interface PickTreeItem {
  id: string;
  title: string;
  children: PickTreeItem[];
}

interface PickRow {
  id: string;
  title: string;
  hasChildren: boolean;
  guides: SpecRow["guides"];
}

const pickCollapsed = ref<Set<string>>(new Set());
const pickInitializedFor = ref(""); // 已按哪个 spec 快照物化过默认全选（spec 变了重新全选）

/** 确认后的 spec（wizard.spec）→ 树；层级跳变按父级+1 平滑，与阶段 3 specTree 同口径。 */
const pickTree = computed<PickTreeItem[]>(() => {
  const items: PickTreeItem[] = [];
  const stack: PickTreeItem[] = [];
  let prevLevel = 0;
  for (const node of wizard.value?.spec || []) {
    const raw = Math.max(1, Math.floor(node.level || 1));
    const level = raw > prevLevel + 1 ? prevLevel + 1 : raw;
    prevLevel = level;
    while (stack.length >= level) stack.pop();
    const item: PickTreeItem = { id: node.node_id, title: node.title, children: [] };
    if (stack.length) stack[stack.length - 1].children.push(item);
    else items.push(item);
    stack.push(item);
  }
  return items;
});

/** id → 父 id / 全部子孙 id（级联与三态计算用）。 */
const pickRelations = computed(() => {
  const parent = new Map<string, string | null>();
  const descendants = new Map<string, string[]>();
  const walk = (item: PickTreeItem, parentId: string | null): string[] => {
    parent.set(item.id, parentId);
    const all: string[] = [];
    for (const child of item.children) all.push(child.id, ...walk(child, item.id));
    descendants.set(item.id, all);
    return all;
  };
  for (const item of pickTree.value) walk(item, null);
  return { parent, descendants };
});

const pickRows = computed<PickRow[]>(() => {
  const out: PickRow[] = [];
  const walk = (list: PickTreeItem[], prefix: PickRow["guides"]) => {
    list.forEach((item, i) => {
      const isLast = i === list.length - 1;
      out.push({
        id: item.id,
        title: item.title,
        hasChildren: item.children.length > 0,
        guides: prefix.length ? [...prefix, isLast ? "elbow-last" : "elbow-mid"] : [],
      });
      if (item.children.length && !pickCollapsed.value.has(item.id)) {
        walk(item.children, [...prefix, isLast ? "blank" : "line"]);
      }
    });
  };
  walk(pickTree.value, []);
  return out;
});

function togglePickCollapse(id: string) {
  const next = new Set(pickCollapsed.value);
  if (!next.delete(id)) next.add(id);
  pickCollapsed.value = next;
}

/** 三态：叶子看自身；父节点看自身+全部子孙——全勾=checked、全不勾=unchecked、其余=半选（不进提交清单）。 */
function pickState(id: string): "checked" | "unchecked" | "indeterminate" {
  const selected = selectedNodes.value;
  const desc = pickRelations.value.descendants.get(id) || [];
  if (!desc.length) return selected.has(id) ? "checked" : "unchecked";
  const checked = desc.filter((item) => selected.has(item)).length + (selected.has(id) ? 1 : 0);
  if (checked === 0) return "unchecked";
  if (checked === desc.length + 1) return "checked";
  return "indeterminate";
}

/** 勾父→子孙全勾；取消父→子孙全取消；再沿祖先链同步：子孙全勾才勾父，否则父退出清单（呈半选/未选）。 */
function togglePick(id: string) {
  const next = new Set(selectedNodes.value);
  const { parent, descendants } = pickRelations.value;
  const targetChecked = pickState(id) !== "checked";
  for (const item of [id, ...(descendants.get(id) || [])]) {
    if (targetChecked) next.add(item);
    else next.delete(item);
  }
  let ancestor = parent.get(id) || null;
  while (ancestor) {
    const desc = descendants.get(ancestor) || [];
    if (desc.every((item) => next.has(item))) next.add(ancestor);
    else next.delete(ancestor);
    ancestor = parent.get(ancestor) || null;
  }
  selectedNodes.value = next;
}

function selectAllPicks() {
  selectedNodes.value = new Set(specNodeIds());
}

function clearPicks() {
  selectedNodes.value = new Set();
}

/** 进入撰写页（且尚无任务）时按当前 spec 物化默认全选；同一 spec 只物化一次，用户清空后不回填。 */
function ensurePickInitialized() {
  const signature = specNodeIds().join("|");
  if (!signature || pickInitializedFor.value === signature) return;
  pickInitializedFor.value = signature;
  selectedNodes.value = new Set(specNodeIds());
  pickCollapsed.value = new Set();
}

watch(
  [stageIndex, () => wizard.value?.spec, () => task.value],
  () => {
    if (stageIndex.value === 3 && !task.value) ensurePickInitialized();
  },
  { immediate: true },
);

// 进入需求确认阶段时同步口径编辑态（23 号 O3/O4）：本地改动保留在阶段内，重进以已存值为准
// （含"重进时已在本阶段"的恢复场景——wizard id 变化同样触发）
watch([stageIndex, () => wizard.value?.id], ([index]) => {
  if (index === 1) syncCapabilityFromWizard();
});

/** 历史模板素材数（23 号 O7）：大纲生成将参照其目录结构（仅层级/覆盖面，不照抄章节名）。 */
function isHistoryTemplateCategory(category?: string | null): boolean {
  const text = (category || "").trim();
  return Boolean(text) && (text.includes("历史模板") || text === "HistoryDoc");
}
const historyTemplateCount = computed(
  () =>
    materials.value.filter(
      (item) => item.index_status === "indexed" && isHistoryTemplateCategory(item.category),
    ).length,
);

function onStartWriting() {
  if (!wizard.value) return;
  // 提交清单按 spec 顺序（Set 的插入顺序受级联操作影响，不可直接用）
  const nodeIds = specNodeIds().filter((id) => selectedNodes.value.has(id));
  if (!nodeIds.length) {
    pageError.value = "请至少勾选一个要撰写的章节";
    return;
  }
  if (!bridge.available.value) {
    pageError.value = "撰写需要 Word 插件环境，请从 Word 的任务面板打开本页";
    return;
  }
  void withBusy("writing", async () => {
    // §5.6 初始锚点：点「开始撰写」时在 Word 光标处打锚点书签，逐章插入都锚定其后
    const anchored = await bridge.createBookmark(ANCHOR_BOOKMARK);
    if (!anchored.success) {
      throw new Error(anchored.error || "创建插入锚点失败，请在 Word 中点击插入起始位置后重试");
    }
    anchorLost.value = false;
    const created = await createWritingTask(wizard.value!.id, nodeIds);
    trackTask(created);
  });
}

/** 锚点失效的软降级（§8）：在 Word 光标处重建锚点书签，然后补写待写入队列。 */
async function repositionAnchor() {
  if (busy.value) return;
  writeError.value = "";
  try {
    const result = await bridge.createBookmark(ANCHOR_BOOKMARK);
    if (!result.success) throw new Error(result.error || "重建插入锚点失败，请重试");
    anchorLost.value = false;
    pushLog("ok", "已重新定位插入点，继续写入待写章节");
    const queue = [...awaitingWrite.value];
    for (const nodeId of queue) {
      await writeSection(nodeId);
    }
  } catch (error) {
    writeError.value = error instanceof Error ? error.message : "重建插入锚点失败，请重试";
  }
}

/** 审读轮正在审读的批（2026-11-19 用户反馈）：全目录展示时给对应章节标「审读中」；
 * 每收到新批整体替换（上一批自动清除），进入修订阶段/任务终态清空。 */
const reviewingNodes = ref<Set<string>>(new Set());

function trackTask(next: WizardWritingTask) {
  stopTaskStream();
  stopTaskPoll();
  // 单章任务（行级「生成 / 重生成」）：该章此前没有生成结果（失败 / 没轮到）的是首次生成，日志不说"重生成"——
  // 须在清空章节清单之前判断
  const singleNode =
    next.continue_of && Array.isArray(next.selected_nodes) && next.selected_nodes.length === 1
      ? next.selected_nodes[0]
      : "";
  const singleStatus = singleNode
    ? sections.value.find((item) => item.node_id === singleNode)?.status
    : undefined;
  taskId.value = next.id;
  task.value = next;
  sections.value = [];
  repicking.value = false; // 续写 / 单章重生成的新任务：回到任务面板
  reviewingNodes.value = new Set();
  reviewFindingsExpanded.value = false;
  awaitingWrite.value = [];
  writeError.value = "";
  anchorLost.value = false;
  writingNode.value = "";
  eventLog.value = [];
  const isReview = (next.summary as Record<string, unknown> | null)?.action === "review";
  // 只撰写了部分章节时不说「全文」（selected_nodes 为空 = 全选）
  const selectedCount = Array.isArray(next.selected_nodes) ? next.selected_nodes.length : 0;
  const scopeText = selectedCount && selectedCount < specNodeIds().length ? "所选章节" : "全文";
  // trackTask 只在重开页面恢复时才会拿到**已结束**的任务（进行中的完成由 refreshTask 记）：
  // 如实说上一轮的结果，不能再说"已提交"（2026-12-08 生产工单：取消的任务重开后日志写"撰写任务已提交"）
  const restoredReview = String((next.summary as Record<string, unknown> | null)?.action || "").startsWith("review");
  const submitText = isReview
    ? "AI 审读任务已提交——先逐章找问题，再自动修订重点章节"
    : next.continue_of
      ? singleStatus === "generated" || singleStatus === "written"
        ? "单章重生成任务已提交"
        : "单章生成任务已提交"
      : writeMode.value === "review"
        ? `撰写任务已提交——${scopeText}云端生成，完成后统一写入 Word（建议先「AI 审读优化全稿」再写入）`
        : "撰写任务已提交";
  if (next.status === "cancelled") pushLog("info", "上一轮撰写已取消");
  else if (next.status === "failed") pushLog("error", next.error_message || "上一轮撰写失败");
  else if (next.status === "completed") pushLog("info", restoredReview ? "上一轮审读已完成" : "上一轮撰写已完成");
  else pushLog("info", submitText);
  void primeTaskSectionsThenListen(next.id);
  startTaskPoll();
}

/** 先回填章节终态再开流：SSE 无 Last-Event-ID 会从 0 全量回放，已 written 章节必须先已知，
 * 幂等防护才能跳过（否则重开页面会把已写章节重复插入 Word）；顺带把已生成未写入章节
 * 入队补写（§4.3 断点续作：撰写中重开页面继续写入"已生成未写入"章节）。
 * 章节清单 = 跨任务全稿底座 + 当前任务的行。底座 2026-11-19 为审读轮引入（全目录展示，底座章 task_id
 * 指向其源撰写任务）；2026-12-08 起撰写轮同样先拉——续写 / 单章重生成后最新任务只含部分章节，
 * 只看它会把其余章节连同它们的 Word 写入状态从目录里丢掉（59 章已写入显示成「已写入 0 / 1 章」，
 * 「替换 Word 中本章」也跟着藏起来）。 */
async function primeTaskSectionsThenListen(id: string) {
  sectionsReady.value = false;
  try {
    if (wizard.value) {
      try {
        for (const row of await listLatestSections(wizard.value.id)) {
          const status = (["pending", "generating", "generated", "written", "failed"] as const).includes(
            row.status as never,
          )
            ? (row.status as WizardSection["status"])
            : "generated";
          upsertSection({
            node_id: row.node_id,
            title: row.title,
            status,
            word_count: row.word_count ?? undefined,
            task_id: row.task_id,
          });
        }
      } catch {
        /* 底座失败不阻断：靠当前任务回填（退回旧的部分列表行为） */
      }
    }
    for (const row of await listWritingSections(id)) upsertSection({ ...row, task_id: id });
    if (!isReviewTask.value && writeMode.value === "auto") {
      for (const item of sections.value.filter((section) => section.status === "generated")) {
        enqueueWrite(item.node_id);
      }
      pumpWriteQueue();
    }
  } catch {
    /* 回填失败：交由 5s 轮询与 SSE 回放补齐 */
  } finally {
    sectionsReady.value = true;
  }
  void listenTask(id);
}

function stopTaskStream() {
  if (streamController) {
    streamController.abort();
    streamController = null;
  }
}

function stopTaskPoll() {
  if (taskPollTimer) {
    clearInterval(taskPollTimer);
    taskPollTimer = null;
  }
}

async function listenTask(id: string) {
  stopTaskStream();
  const controller = new AbortController();
  streamController = controller;
  let lastEventId = "";
  // §4.3 断线重连：记录服务端 id: 行，重连带 Last-Event-ID 增量回放；
  // 任务终态即停；5s 轮询兜底仍在跑
  while (!controller.signal.aborted && taskRunning.value) {
    try {
      const headers: Record<string, string> = { Accept: "text/event-stream" };
      const token = wizardToken();
      if (token) headers.Authorization = `Bearer ${token}`;
      if (lastEventId) headers["Last-Event-ID"] = lastEventId;
      const response = await fetch(wizardStreamUrl(id), { headers, signal: controller.signal });
      if (!response.ok || !response.body) throw new Error(`SSE 连接失败（${response.status}）`);
      const reader = response.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";
      while (true) {
        const result = await reader.read();
        if (result.done) break;
        buffer += decoder.decode(result.value, { stream: true });
        const blocks = buffer.split("\n\n");
        buffer = blocks.pop() || "";
        blocks.forEach((block) => {
          const lines = block.split("\n");
          const idLine = lines.find((item) => item.startsWith("id:"));
          if (idLine) lastEventId = idLine.slice(3).trim();
          const line = lines.find((item) => item.startsWith("data:"));
          if (!line) return;
          try {
            handleTaskEvent(JSON.parse(line.slice(5).trim()) as Record<string, unknown>);
          } catch {
            /* ignore replay noise */
          }
        });
      }
    } catch {
      /* 退避后重连；轮询兜底仍在跑 */
    }
    if (controller.signal.aborted || !taskRunning.value) break;
    await new Promise((resolve) => setTimeout(resolve, 2_000));
  }
  if (streamController === controller) streamController = null;
}

function handleTaskEvent(event: Record<string, unknown>) {
  const type = String(event.type || "");
  if (type === "status") {
    const status = String(event.status || "");
    if (status === "completed" || status === "failed" || status === "cancelled") {
      reviewingNodes.value = new Set(); // 终态清掉「审读中」标记
      void refreshTask();
    }
  } else if (type === "phase") {
    const phase = String(event.phase || "");
    if (phase === "reviewing") {
      pushLog("info", `开始 AI 审读（共 ${event.section_total || "?"} 章）…`);
    } else if (phase === "revising") {
      reviewingNodes.value = new Set(); // 批审读全部结束，进入修订
      pushLog("info", `审读完成，开始修订 ${event.section_total || 0} 个重点章节…`);
    } else if (phase === "auto_fixing") {
      pushLog("info", `质检发现不合格项，自动修复中（第 ${event.round || 1} 轮，涉及 ${event.section_total || 0} 章）…`);
    } else {
      pushLog("info", `开始逐章撰写（共 ${event.section_total || "?"} 章）`);
    }
  } else if (type === "review_batch") {
    // 正在审读的批（整批替换：SSE 重放时旧批事件不残留）
    const nodes = Array.isArray(event.nodes) ? (event.nodes as unknown[]).map(String) : [];
    reviewingNodes.value = new Set(nodes);
  } else if (type === "review_findings") {
    pushLog("info", `AI 审读已发现 ${event.total || 0} 个问题…`);
  } else if (type === "revision_completed") {
    const nodeId = String(event.node_id || "");
    // 修订不自动写入 Word：章节此前多已写入，自动插入会成稿重复——统一走「替换 Word 中本章」
    upsertSection({
      node_id: nodeId,
      title: String(event.title || ""),
      status: "generated",
      word_count: Number(event.word_count || 0),
      task_id: taskId.value || undefined,
    });
    pushLog("ok", `修订完成 ${nodeId} ${displayTitle(nodeId, String(event.title || ""))}——修订版已保存，Word 中仍是旧版；在目录该章行点「替换 Word 中本章」原位更新`);
  } else if (type === "section_started") {
    const nodeId = String(event.node_id || "");
    // SSE 重放幂等：written 是终态，不被旧的 started 事件降级（否则紧随的 completed 防护会失效）
    if (isWrittenForReplay(nodeId)) return;
    upsertSection({
      node_id: nodeId,
      title: String(event.title || event.node_id || ""),
      status: "generating",
      task_id: taskId.value || undefined,
    });
  } else if (type === "section_completed") {
    const nodeId = String(event.node_id || "");
    // SSE 重放（刷新/HMR 重挂载后从头回放）幂等保护：已写入是终态，不降级、不重复写入
    if (isWrittenForReplay(nodeId)) return;
    upsertSection({
      node_id: nodeId,
      title: String(event.title || ""),
      status: "generated",
      word_count: Number(event.word_count || 0),
      task_id: taskId.value || undefined,
    });
    pushLog("ok", `完成章节 ${event.node_id} ${displayTitle(String(event.node_id), String(event.title || ""))}`);
    if (writeMode.value === "auto") {
      enqueueWrite(nodeId);
      pumpWriteQueue();
    } else awaitingWrite.value.push(nodeId);
  } else if (type === "section_failed") {
    upsertSection({
      node_id: String(event.node_id || ""),
      status: "failed",
      error_message: String(event.error || "生成失败"),
      task_id: taskId.value || undefined,
    });
    pushLog("error", `章节失败 ${event.node_id}：${String(event.error || "生成失败")}`);
  } else if (type === "error") {
    pushLog("error", String(event.message || "任务失败"));
  }
}

/**
 * SSE 重放的 written 终态判定（section_started / section_completed 的幂等保护用）。
 * 审读轮：任何已写入行都不降级（底座章被修订时保持「已写入」，修订结果由 revision_completed 覆盖）。
 * 撰写轮：只认**当前任务**的 written 行——底座里其他任务已写入的章被重新撰写时，行要切到本任务，
 * 否则新版内容不会出现在目录里，用户也就看不到「替换 Word 中本章」。
 */
function isWrittenForReplay(nodeId: string): boolean {
  const row = sections.value.find((item) => item.node_id === nodeId);
  if (!row || row.status !== "written") return false;
  return isReviewTask.value || row.task_id === taskId.value;
}

function startTaskPoll() {
  stopTaskPoll();
  taskPollTimer = setInterval(() => {
    void refreshTask(true);
  }, 5_000);
}

async function refreshTask(quiet = false) {
  if (!taskId.value) return;
  try {
    const [current, sectionRows] = await Promise.all([
      import("@/api/bidWizard").then((m) => m.getWritingTask(taskId.value)),
      listWritingSections(taskId.value),
    ]);
    task.value = current;
    // 行级 task_id：审读任务轮询回填的行属于当前任务（否则会 merge 到底座章的源任务 id 上）
    for (const row of sectionRows) upsertSection({ ...row, task_id: taskId.value });
    if (!taskRunning.value) {
      stopTaskPoll();
      stopTaskStream();
      refreshWallet();
      if (current.status === "completed") pushLog("ok", taskStatusText.value);
      if (current.status === "failed") pushLog("error", current.error_message || "任务失败");
      if (current.status === "cancelled") pushLog("info", "任务已取消");
      // 恢复场景：已生成未写入的章节进入待写入队列。
      // 审读任务除外——修订章此前多已写入 Word，自动插入会成稿重复（统一走「替换 Word 中本章」）
      if (!isReviewTask.value) {
        const pending = sectionRows.filter((row) => row.status === "generated").map((row) => row.node_id);
        for (const node of pending) enqueueWrite(node);
        pumpWriteQueue();
      }
    }
  } catch (error) {
    if (!quiet) pageError.value = friendlyError(error, "读取撰写任务失败");
  }
}

/** 写入请求入队（去重；确认模式待写队列与自动模式串行队列共用）。 */
function enqueueWrite(nodeId: string) {
  if (!awaitingWrite.value.includes(nodeId)) awaitingWrite.value.push(nodeId);
}

/** 自动模式串行推进待写队列：写入空闲时取队首开写；确认模式/写入中/无任务不动。 */
function pumpWriteQueue() {
  if (writeMode.value !== "auto" || writingNode.value || !taskId.value || !awaitingWrite.value.length) return;
  void writeSectionForRow(taskId.value, awaitingWrite.value[0]);
}

/** 把一章写入 Word（书签锚点推进 + 章首/章尾书签对 + 图表预处理 + written 回报）。 */
async function writeSection(nodeId: string) {
  return writeSectionForRow(sectionTaskId(nodeId), nodeId);
}

/** 章节行上的「写入 Word」：先过样式提示（同一页面只提示第一次）再写本章。
 *  writeSection 本身不提示——「重新定位插入点」的续写与自动推进队列是已经提示过的那一次写入的继续。 */
function onWriteSectionFromRow(nodeId: string) {
  void (async () => {
    if (!(await ensureStylesBeforeWrite("row"))) return;
    await writeSection(nodeId);
  })();
}

/** 「重新写入 Word」批量动作可跨任务消费各章最新内容（决策 31），故接受行级 task_id。 */
async function writeSectionForRow(rowTaskId: string, nodeId: string) {
  if (!rowTaskId) return;
  if (writingNode.value) {
    // 正在写别的章：当前任务的同章请求排队等 pump（此前直接 return 会把章节静默丢掉，
    // 首章大插入耗时数分钟期间完成的章节全部漏写）；跨任务批量重写串行 await 不会走到这里。
    if (rowTaskId === taskId.value) enqueueWrite(nodeId);
    return;
  }
  writingNode.value = nodeId;
  writeError.value = "";
  let ok = false;
  try {
    const content = await getWritingSectionContent(rowTaskId, nodeId);
    if (!content.content) throw new Error("章节内容为空");
    // 题注按节编号（图 节号-N）：逐节写入时避免每节都从"图 1"重新起号
    const prepared = await prepareChartAssets(content.content, { numberPrefix: nodeId });
    const marks = sectionBookmarks(nodeId);
    const result = await bridge.insertSection(prepared.content, {
      anchorBookmark: ANCHOR_BOOKMARK,
      sectionStartBookmark: marks.start,
      sectionEndBookmark: marks.end,
      label: `AI 撰写：${displayTitle(nodeId, content.title)}`,
      images: prepared.images,
    });
    if (!result.success) {
      if (result.code === "snapshot_stale" || result.code === "bookmark_missing") {
        anchorLost.value = true;
        writeError.value = "Word 插入锚点失效（文档结构变化或书签被删）；请重新定位插入点后继续写入";
      } else {
        writeError.value = result.error || "写入 Word 失败";
      }
      if (rowTaskId === taskId.value) enqueueWrite(nodeId); // 失败保留在队列（不自动重试，防死循环）
      return;
    }
    await markSectionWritten(rowTaskId, nodeId);
    upsertSection({ node_id: nodeId, status: "written" });
    pushLog("ok", `已写入 Word：${displayTitle(nodeId, content.title)}（Ctrl+Z 可撤销本章）`);
    const index = awaitingWrite.value.indexOf(nodeId);
    if (index >= 0) awaitingWrite.value.splice(index, 1);
    ok = true;
  } catch (error) {
    writeError.value = friendlyError(error, "写入 Word 失败");
    if (rowTaskId === taskId.value) enqueueWrite(nodeId); // 失败保留在队列（不自动重试，防死循环）
  } finally {
    writingNode.value = "";
    if (ok) pumpWriteQueue(); // 成功后串行写下一章；失败停在队首等下一事件/手动恢复
  }
}

function onCancelTask() {
  if (!taskId.value) return;
  void withBusy("writing", async () => {
    await cancelWritingTask(taskId.value);
    await refreshTask();
  });
}

/** 可重新选章续写：当前任务已结束、章节清单已回填。撰写轮始终提供（补写未完成的章节，或整批重写）；
 * 审读轮只在仍有未生成章节时提供（它的目录是全稿底座，缺失的章节来自更早的撰写轮）。 */
const canContinueWriting = computed(
  () =>
    Boolean(wizard.value && task.value) &&
    sectionsReady.value &&
    !taskRunning.value &&
    (isReviewTask.value ? unfinishedNodes.value.length > 0 : true),
);
const continueWritingText = computed(() =>
  unfinishedNodes.value.length ? `继续撰写（${unfinishedNodes.value.length} 章未生成）` : "重新撰写章节",
);
const repickHint = computed(() =>
  unfinishedNodes.value.length
    ? `已默认勾选 ${unfinishedNodes.value.length} 章尚未生成的章节（已生成的不重复撰写、不重复计费），可自行增减；不续写点「返回」。`
    : "各章节均已生成。要重写请勾选章节，不重写点「返回」。",
);
const failedSectionCount = computed(() => sections.value.filter((item) => item.status === "failed").length);
/** 已结束任务头部「还有几章没生成」的说明：按结束原因措辞，别把用户自己没勾的章节说成出了问题。 */
const continueWritingHint = computed(() => {
  if (isReviewTask.value || !unfinishedNodes.value.length) return "";
  const count = unfinishedNodes.value.length;
  const status = task.value?.status;
  if (status === "cancelled") {
    return `撰写已取消，还有 ${count} 章未生成——点「继续撰写」补写这些章节，或在下方目录对单章点「生成」。`;
  }
  if (status === "failed") {
    return `撰写失败，还有 ${count} 章未生成——点「继续撰写」重新撰写，或在下方目录对单章点「生成」。`;
  }
  const failed = failedSectionCount.value;
  return `大纲中还有 ${count} 章没有生成内容${failed ? `（其中 ${failed} 章上一轮生成失败）` : ""}——需要时点「继续撰写」，或在下方目录对单章点「生成」。`;
});

/** 「继续撰写」的默认勾选：只勾还没有生成内容的章节（已生成的不重复撰写、不重复计费）。
 * 缺内容的父章节连带其全部子章节——父章只写章首导语的前提是子章同批（后端 chapter_intro_plan），
 * 单补父章会走全量正文、与子章正文重复；再按「子孙全勾才勾父」同步祖先，与 togglePick 同口径。 */
function defaultContinuePicks(): Set<string> {
  const { descendants } = pickRelations.value;
  const next = new Set<string>();
  for (const id of unfinishedNodes.value) {
    next.add(id);
    for (const child of descendants.get(id) || []) next.add(child);
  }
  for (const id of specNodeIds()) {
    const desc = descendants.get(id);
    if (!desc?.length) continue;
    if (desc.every((item) => next.has(item))) next.add(id);
    else next.delete(id);
  }
  return next;
}

/** 任务已结束后重新选章：回到章节勾选树；已结束的任务上下文保留，不续写点「返回」即回到任务面板。
 * 「开始撰写」走原流程（Word 当前光标处建锚点 + 新建一个撰写任务）。 */
function onContinueWriting() {
  if (!wizard.value || busy.value || !canContinueWriting.value) return;
  selectedNodes.value = defaultContinuePicks();
  pickCollapsed.value = new Set();
  repicking.value = true;
}

const previewModal = reactive({
  open: false,
  nodeId: "",
  title: "",
  content: "",
});

const previewSegments = computed(() =>
  previewModal.content ? splitMermaidFences(previewModal.content) : [],
);

async function previewSection(nodeId: string) {
  if (!taskId.value) return;
  const content = await getWritingSectionContent(sectionTaskId(nodeId), nodeId);
  previewModal.nodeId = nodeId;
  previewModal.title = displayTitle(nodeId, content.title);
  previewModal.content = content.content || "";
  previewModal.open = true;
}

/** 行级「重生成」按钮文案：有生成结果的是重写；失败 / 没轮到的是首次生成。 */
function regenerateLabel(section: WizardSection): string {
  return section.status === "generated" || section.status === "written" ? "重生成" : "生成";
}

function onRegenerateSection(nodeId: string) {
  if (!taskId.value || taskRunning.value) return;
  const rowStatus = sections.value.find((item) => item.node_id === nodeId)?.status;
  // 没生成成功的章节（失败 / 取消时没轮到）没有"旧章"可替换，确认文案不说替换
  const isFirstWrite = rowStatus !== "generated" && rowStatus !== "written";
  Modal.confirm({
    title: isFirstWrite ? "生成本章？" : "重新生成本章？",
    content: isFirstWrite
      ? "将以当前大纲生成该章（计一次撰写费用），完成后可写入 Word。"
      : "将以当前大纲重新生成该章（新计一次撰写费用），完成后需手动替换 Word 中的旧章。",
    okText: isFirstWrite ? "生成" : "重新生成",
    cancelText: "取消",
    onOk: () =>
      withBusy("writing", async () => {
        const created = await regenerateWritingSection(taskId.value, nodeId);
        previewModal.open = false;
        trackTask(created);
      }),
  });
}

/** 重生成完成后替换 Word 中的旧章（书签对删旧插新，同一撤销单元）。 */
async function replaceSectionInWord(nodeId: string) {
  if (!taskId.value || writingNode.value) return;
  const rowTaskId = sectionTaskId(nodeId);
  writingNode.value = nodeId;
  writeError.value = "";
  try {
    const content = await getWritingSectionContent(rowTaskId, nodeId);
    if (!content.content) throw new Error("章节内容为空");
    // 题注按节编号（图 节号-N）：替换旧章时与本节原编号口径保持一致
    const prepared = await prepareChartAssets(content.content, { numberPrefix: nodeId });
    const marks = sectionBookmarks(nodeId);
    const result = await bridge.sectionReplace(marks.start, marks.end, prepared.content, {
      sectionStartBookmark: marks.start,
      sectionEndBookmark: marks.end,
      anchorBookmark: ANCHOR_BOOKMARK, // 锚点落在被删范围内时由插件推进到新章末尾
      label: `AI 重写：${displayTitle(nodeId, content.title)}`,
      images: prepared.images,
    });
    if (!result.success) {
      writeError.value =
        result.code === "bookmark_missing"
          ? "Word 中的本章书签不存在（旧版写入或书签被删），请定位到本章后手动插入新内容"
          : result.error || "替换 Word 章节失败";
      return;
    }
    await markSectionWritten(rowTaskId, nodeId);
    upsertSection({ node_id: nodeId, status: "written" });
    pushLog("ok", `已替换 Word 中的本章：${displayTitle(nodeId, content.title)}`);
  } catch (error) {
    writeError.value = friendlyError(error, "替换 Word 章节失败");
  } finally {
    writingNode.value = "";
  }
}

const writtenCount = computed(() => sections.value.filter((item) => item.status === "written").length);
const generatedCount = computed(() => sections.value.filter((item) => item.status === "generated").length);
/** 待写入章节全部是「已写入过 Word 的重写版」（单章重生成后）：批量「写入 Word」只会在光标处再插一份，
 * 更新文档应逐章「替换 Word 中本章」——批量按钮降为次要，不抢主按钮位。 */
const pendingWriteAllRewritten = computed(() => {
  const pending = sections.value.filter((item) => item.status === "generated");
  return pending.length > 0 && pending.every((item) => writtenInWord.value.has(item.node_id));
});
/** 已写入 Word 的累计字数（真实计数代替时间预估）。 */
const writtenWords = computed(() =>
  sections.value
    .filter((item) => item.status === "written")
    .reduce((sum, item) => sum + (item.word_count || 0), 0),
);

// ---- 撰写完成态报告（23 号 O1/O2/O9）：全稿质检 / 得分点覆盖 / 复制全稿 ----
/** summary.doc_checks：机检条目（旧任务无此字段=空数组，卡片整体隐藏——决策 42 口径）。 */
const docChecks = computed<WizardDocCheck[]>(() => {
  const raw = task.value?.summary?.doc_checks;
  if (!Array.isArray(raw)) return [];
  return (raw as Record<string, unknown>[])
    .filter((item) => item && typeof item === "object")
    .map((item) => ({
      severity: String(item.severity || "warning"),
      node_id: String(item.node_id || ""),
      type: String(item.type || ""),
      detail: String(item.detail || ""),
    }));
});
const docCheckErrors = computed(() => docChecks.value.filter((item) => item.severity === "error"));
const docCheckWarnings = computed(() => docChecks.value.filter((item) => item.severity !== "error"));
/** summary.auto_fix（2026-10-25 质检自动修复闭环）：系统自动修复轮次/修复数/残留 error 数；
 * 复盘轮补充：图表编号重排与超稿压缩计数（旧任务无字段=0，徽标自动隐藏）。 */
const autoFixInfo = computed(() => {
  const raw = task.value?.summary?.auto_fix;
  if (!raw || typeof raw !== "object") return null;
  const record = raw as Record<string, unknown>;
  return {
    enabled: record.enabled !== false,
    rounds: Number(record.rounds) || 0,
    fixedTotal: Number(record.fixed_total) || 0,
    remainingErrors: Number(record.remaining_errors) || 0,
    renumberedCaptions: Number(record.renumbered_captions) || 0,
    compressedNodes: Array.isArray(record.compressed_nodes) ? record.compressed_nodes.length : 0,
  };
});
/** summary.length（2026-12-09 篇幅口径）：撰写时篇幅不足、已自动续写的正文小节；旧任务无此字段。 */
const lengthInfo = computed(() => {
  const raw = task.value?.summary?.length;
  if (!raw || typeof raw !== "object") return null;
  const record = raw as Record<string, unknown>;
  const continued = Array.isArray(record.continued_nodes) ? record.continued_nodes.length : 0;
  return {
    continuedNodes: continued,
    fromWords: Number(record.continued_from_words) || 0,
    targetWords: Number(record.word_target) || 0,
    words: Number(record.word_count) || 0,
  };
});
/** summary.score_coverage：得分点覆盖矩阵；空数组（无评分台账/旧任务）隐藏卡片。 */
const scoreCoverage = computed<WizardScoreCoverage[]>(() => {
  const raw = task.value?.summary?.score_coverage;
  if (!Array.isArray(raw)) return [];
  return (raw as Record<string, unknown>[])
    .filter((item) => item && typeof item === "object")
    .map((item) => ({
      title: String(item.title || ""),
      weight: typeof item.weight === "string" ? item.weight : "",
      criteria: typeof item.criteria === "string" ? item.criteria : "",
      is_business: item.is_business === true,
      needs_bidder_facts: item.needs_bidder_facts === true,
      covered_by: Array.isArray(item.covered_by) ? (item.covered_by as unknown[]).map(String) : [],
    }))
    .filter((item) => item.title);
});
/** 商务/报价类得分点（E3）：商务人工准备、不计入覆盖；技术类未覆盖才提示补章。 */
const businessScoreItems = computed(() => scoreCoverage.value.filter((item) => item.is_business));
/** 得分依据为投标人既有事实的得分点（33 号 §5.2）：靠商务附件得分、技术章认领不了，
 *  既不算「已覆盖」也不算「未覆盖」——混进未覆盖会变成虚假的补章提示。 */
const bidderFactScoreItems = computed(
  () => scoreCoverage.value.filter((item) => !item.is_business && item.needs_bidder_facts),
);
const uncoveredScoreItems = computed(
  () => scoreCoverage.value.filter((item) => !item.is_business && !item.needs_bidder_facts && !item.covered_by.length)
);
/** 覆盖卡每行徽标文案：商务 → 人工准备；既有事实 → 需商务附件支撑；其余看有无章节响应。 */
function coverageBadgeText(item: WizardScoreCoverage): string {
  if (item.is_business) return "商务人工准备";
  if (item.needs_bidder_facts) return "需商务附件支撑";
  return item.covered_by.length ? "已覆盖" : "未覆盖";
}
/** summary.fig_stats（批次五 E1 观察）：全稿图表块计数；旧任务无该字段。 */
const figStats = computed<WizardFigStats | null>(() => {
  const raw = task.value?.summary?.fig_stats;
  if (!raw || typeof raw !== "object") return null;
  const record = raw as Record<string, unknown>;
  return {
    fig_mode: typeof record.fig_mode === "string" ? record.fig_mode : "mermaid",
    mermaid: Number(record.mermaid) || 0,
    bidfig: Number(record.bidfig) || 0,
    degraded: Number(record.degraded) || 0,
  };
});

// ---- 审读-修订轮（23 号 O5）：发起确认（计费透明预估）+ 审读报告 ----

/** summary.findings（审读轮）：Reader 逐章问题清单；low 只进报告、high/medium 已自动修订。 */
interface ReviewFinding {
  node_id: string;
  severity: "high" | "medium" | "low";
  where: string;
  issue: string;
}
const reviewFindings = computed<ReviewFinding[]>(() => {
  const raw = task.value?.summary?.findings;
  if (!isReviewTask.value || !Array.isArray(raw)) return [];
  return (raw as Record<string, unknown>[])
    .filter((item) => item && typeof item === "object")
    .map((item) => ({
      node_id: String(item.node_id || ""),
      severity: (["high", "medium", "low"].includes(String(item.severity))
        ? String(item.severity)
        : "low") as ReviewFinding["severity"],
      where: String(item.where || ""),
      issue: String(item.issue || ""),
    }))
    .filter((item) => item.issue);
});
const reviewRevisedCount = computed(() => {
  const raw = task.value?.summary?.revised_total;
  return Number(raw) || 0;
});
/** 问题明细默认收起（2026-11-19 用户反馈：明细占屏大、多数用户只看概要）——
 * 收起态只看严重程度分布 + 修订/待修订统计，愿意看再展开；切任务重置为收起。 */
const reviewFindingsExpanded = ref(false);
/** 概要行的严重程度分布（严重/中等/轻微各几条）。 */
const reviewSeverityCounts = computed(() => {
  const counts = { high: 0, medium: 0, low: 0 };
  for (const item of reviewFindings.value) counts[item.severity] += 1;
  return counts;
});
/** 待继续修订的章（上轮 severity 优先选章后、未获单轮修订名额的剩余问题章）。 */
interface ReviewPendingNode {
  node_id: string;
  top_severity: "high" | "medium";
}
const reviewPending = computed<ReviewPendingNode[]>(() => {
  if (!isReviewTask.value) return [];
  const raw = (task.value?.summary as Record<string, unknown> | null)?.revision_pending;
  if (!Array.isArray(raw)) return [];
  return (raw as Record<string, unknown>[])
    .filter((item) => item && typeof item === "object" && item.node_id)
    .map((item) => ({
      node_id: String(item.node_id),
      top_severity: String(item.top_severity) === "high" ? "high" : "medium",
    }));
});
const reviewPendingHighCount = computed(
  () => reviewPending.value.filter((item) => item.top_severity === "high").length,
);
/** 审读任务的全稿章数（chapters_total）——页面所有「全稿 N 章」口径以此为准，
 * 防止把「本轮修订章数」误当全稿章数（2026-11-19 生产工单：60 章被误读成 20 章）。 */
const reviewChaptersTotal = computed(() => {
  const raw = (task.value?.summary as Record<string, unknown> | null)?.chapters_total;
  return Number(raw) || 0;
});
/** 审读任务的全稿字数（word_count 为终态复算口径，含修订版与未修订章）。 */
const reviewTotalWords = computed(() => {
  const raw = (task.value?.summary as Record<string, unknown> | null)?.word_count;
  return Number(raw) || 0;
});
const REVIEW_SEVERITY_TEXT: Record<ReviewFinding["severity"], string> = {
  high: "严重",
  medium: "中等",
  low: "轻微",
};
/** 可发起审读：撰写任务已完成、非审读轮（一轮封顶）、无进行中任务。 */
const canStartReview = computed(
  () =>
    Boolean(taskId.value) &&
    task.value?.status === "completed" &&
    !isReviewTask.value &&
    !taskRunning.value,
);
function onStartReview() {
  if (!taskId.value || busy.value || !canStartReview.value) return;
  void withBusy("review", async () => {
    // 计费透明预估（照素材索引确认弹窗模式）：量级提示，实际按用量结算
    const estimate = await estimateReviewTask(taskId.value!).catch(() => null);
    let costText = "按实际用量计费";
    if (estimate) {
      costText = `${estimate.chapters} 章约 ${(estimate.total_words / 10000).toFixed(1)} 万字，预计约 ${(estimate.estimated_tokens / 1000).toFixed(1)} 千 token`;
      if (estimate.estimated_points != null) costText += `（约 ${estimate.estimated_points} 积分）`;
    }
    const confirmed = await new Promise<boolean>((resolve) => {
      Modal.confirm({
        title: "发起一轮 AI 审读？",
        content: `AI 将逐章审读全稿找出影响得分的问题（严重/中等问题章节会自动修订，完成后逐章替换进 Word）。${costText}。`,
        okText: "开始审读",
        cancelText: "取消",
        onOk: () => resolve(true),
        onCancel: () => resolve(false),
      });
    });
    if (!confirmed) return;
    const created = await createReviewTask(taskId.value!);
    trackTask(created);
  });
}
const copyDraftBusy = ref(false);
/** 复制全稿 Markdown（23 号 O9 轻量版）：按大纲序聚合已生成章节内容。 */
async function copyFullDraft() {
  if (!taskId.value || copyDraftBusy.value) return;
  copyDraftBusy.value = true;
  try {
    const rows = sortedSections.value.filter((item) => item.status === "generated" || item.status === "written");
    const parts: string[] = [];
    for (const row of rows) {
      // 行级 task_id（审读任务上下文列表含跨任务底座章，须向其源任务取内容）
      const content = await getWritingSectionContent(row.task_id || taskId.value!, row.node_id);
      if (content.content) parts.push(content.content);
    }
    if (!parts.length) {
      window.alert("尚无已生成的章节可复制");
      return;
    }
    await navigator.clipboard.writeText(parts.join("\n\n"));
    pushLog("ok", `已复制全稿文本（Markdown 源，${parts.length} 章）——可粘贴到任意编辑器`);
  } catch (error) {
    pageError.value = friendlyError(error, "复制全稿失败");
  } finally {
    copyDraftBusy.value = false;
  }
}

const TASK_STATUS_TEXT: Record<string, string> = {
  pending: "排队中",
  running: "撰写中",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};
/** 当前任务是否审读轮（23 号 O5 + 2026-11-19 继续修订）：summary.action=review /
 * review_continue（Reader/Revise 编排在同一任务行，续修轮跳过 Reader 只做修订）。 */
const isReviewTask = computed(() =>
  ["review", "review_continue"].includes(
    String((task.value?.summary as Record<string, unknown> | null)?.action || ""),
  ),
);
/** 可继续修订：审读系任务已完成、仍有待修订章、无进行中任务（用户决定，逐段预估确认）。 */
const canContinueReview = computed(
  () =>
    Boolean(taskId.value) &&
    isReviewTask.value &&
    task.value?.status === "completed" &&
    reviewPending.value.length > 0 &&
    !taskRunning.value,
);
function onStartReviewContinue() {
  if (!taskId.value || busy.value || !canContinueReview.value) return;
  void withBusy("review", async () => {
    const estimate = await estimateReviewContinue(taskId.value!).catch(() => null);
    let costText = "按实际用量计费";
    if (estimate) {
      costText = `待修订 ${estimate.chapters} 章约 ${(estimate.total_words / 10000).toFixed(1)} 万字，预计约 ${(estimate.estimated_tokens / 1000).toFixed(1)} 千 token`;
      if (estimate.estimated_points != null) costText += `（约 ${estimate.estimated_points} 积分）`;
    }
    const confirmed = await new Promise<boolean>((resolve) => {
      Modal.confirm({
        title: `继续修订剩余 ${reviewPending.value.length} 章？`,
        content:
          `上一轮审读发现这些章节存在问题但未及自动修订（其中 ${reviewPendingHighCount.value} 章为严重问题）。` +
          `继续后将按原审读结论逐章修订——不再通读全稿，${costText}。` +
          `修订完成后用「替换 Word 中本章」或「重新写入 Word」更新文档；也可以保持现状，仅对个别章节手动「重生成」。`,
        okText: "继续修订",
        cancelText: "暂不修订",
        onOk: () => resolve(true),
        onCancel: () => resolve(false),
      });
    });
    if (!confirmed) return;
    const created = await createReviewContinueTask(taskId.value!);
    trackTask(created);
  });
}
const taskStatusText = computed(() => {
  const status = task.value?.status || "";
  if (isReviewTask.value) {
    const isContinue =
      String((task.value?.summary as Record<string, unknown> | null)?.action || "") ===
      "review_continue";
    if (status === "running") return isContinue ? "AI 修订中" : "AI 审读中";
    if (status === "pending") return isContinue ? "排队修订" : "排队审读";
    if (status === "completed") return isContinue ? "修订完成" : "审读完成";
  }
  return TASK_STATUS_TEXT[status] || "撰写任务";
});
const taskTone = computed<"running" | "waiting" | "done" | "error" | "idle">(() => {
  const status = task.value?.status;
  if (status === "completed") return "done";
  if (status === "failed") return "error";
  if (status === "running") return "running";
  if (status === "pending") return "waiting";
  return "idle";
});

/** 章节行状态灯：generated=橙（待写入），写入 Word 期间该行升级为蓝呼吸。 */
const SECTION_STATUS_TEXT: Record<string, string> = {
  pending: "排队中",
  generating: "生成中",
  generated: "待写入",
  written: "已写入",
  failed: "失败",
};

/** 审读任务上下文的章节行状态文案（2026-11-19 用户反馈：全目录展示时区分
 * 「正在审读的批/正在修订的章/已修订章」与底座章的原内容状态）。 */
function sectionStatusText(section: { node_id: string; status: string; task_id?: string | null }): string {
  if (!isReviewTask.value) {
    // 任务已结束后不会再被处理的章节（取消 / 失败时没轮到）如实显示，不一直挂着「排队中」
    if (!taskRunning.value && (section.status === "pending" || section.status === "generating")) return "未生成";
    return SECTION_STATUS_TEXT[section.status] || section.status;
  }
  if (section.status === "generating") return "修订中";
  if (section.task_id === taskId.value) {
    // 属于本审读任务的行 = 修订章（generated=已修订待替换进 Word；written=已修订并替换）
    return section.status === "written" ? "已修订·已替换" : "已修订";
  }
  return SECTION_STATUS_TEXT[section.status] || section.status;
}

/** 已修订章数：完成后用 summary 权威值；运行中按属于当前审读任务的章节行计数
 * （全目录底座章 task_id 指向源撰写任务，不计入）。 */
const reviewRevisedSoFar = computed(() => {
  if (!isReviewTask.value) return 0;
  if (task.value?.status === "completed") return reviewRevisedCount.value;
  return sections.value.filter((item) => item.task_id === taskId.value).length;
});
function sectionTone(status: string): "waiting" | "running" | "done" | "error" | "todo" {
  if (status === "written") return "done";
  if (status === "failed") return "error";
  if (status === "generating") return "running";
  if (status === "generated") return "todo";
  return "waiting";
}

/** 移除全部 AI 内容（决策 31）：插件书签范围整删（单一撤销单元）→ 服务端 written 回退。 */
function onRemoveAllSections() {
  if (!wizard.value || !taskId.value || taskRunning.value || busy.value) return;
  Modal.confirm({
    title: "移除全部 AI 撰写内容？",
    content: "将删除所有 AI 撰写章节及你在其中的手工修改（一次 Ctrl+Z 可整体恢复）。移除后可「重新写入 Word」，也可在新的 Word 文档中重写整本。",
    okText: "移除全部",
    okType: "danger",
    cancelText: "取消",
    onOk: () =>
      withBusy("writing", async () => {
        const result = await bridge.sectionsRemove("AIWIZ_", "移除 AI 撰写内容");
        if (!result.success) {
          throw new Error(result.error || "移除失败，请稍后重试");
        }
        const removed = Number(result.removed) || 0;
        const missing = Number(result.missing) || 0;
        if (removed === 0) {
          pageError.value =
            missing > 0
              ? "未移除任何章节（章节书签缺失），Word 内容可能已被手动清理"
              : "没有可移除的 AI 章节";
          return;
        }
        await resetWrittenSections(wizard.value!.id);
        writtenInWord.value = new Set(); // Word 里的 AI 章节已全部移除，不再有可替换的旧章
        await refreshTask();
        pushLog(
          "ok",
          `已移除 ${removed} 章 AI 内容${missing ? `（${missing} 章书签缺失未动）` : ""}；可「重新写入 Word」或在新文档中重写`,
        );
      }),
  });
}

// =============================================================== 写入 Word 前的样式提示

/** 用户每次往文档里新插入章节之前先过一次样式提示（始终提示，不判断样式是不是默认值，只把读到的值摆出来）。
 *  面板的话、按钮行为与 bjt.vsto.style.* 三条消息以三方约定为准；换算写成纯函数，便于按同样的输入核对输出。 */
const STYLE_GATE_INTRO =
  "AI 撰写的内容按当前 Word 文档的样式排版：大纲第几级就用「标题几」样式，正文用「正文」样式。文档样式还是默认值时，写进去的标题、字体、行距和首行缩进都不符合标书要求。";
/** 旧插件没有打开样式设置窗口的能力：改为指引去功能区。 */
const STYLE_GATE_LEGACY_HINT =
  "请在 Word 功能区「标捷通」选项卡的「文档格式设置」组里点「标题及正文格式设置」，设置完回到这里点「开始写入」。";
const STYLE_GATE_OPENED = "已打开样式设置窗口。在窗口里设好后点「确定」，再回到这里点「开始写入」。";
/** 打开失败那句后面接的话（失败句自身以「。」收尾，这里不再以「。」开头）。 */
const STYLE_GATE_OPEN_FAILED_SUFFIX =
  "也可以在 Word 功能区「标捷通」选项卡的「文档格式设置」组里点「标题及正文格式设置」。";

/** 字号名称对照（磅 → 中文字号）；不在表里的只显示「N磅」。 */
const FONT_SIZE_NAMES: ReadonlyArray<readonly [number, string]> = [
  [42, "初号"], [36, "小初"], [26, "一号"], [24, "小一"], [22, "二号"], [18, "小二"], [16, "三号"], [15, "小三"],
  [14, "四号"], [12, "小四"], [10.5, "五号"], [9, "小五"], [7.5, "六号"], [6.5, "小六"], [5.5, "七号"], [5, "八号"],
];

/** 数值去掉多余的尾零（2 → "2"，1.5 → "1.5"）。 */
function styleNumber(value: number): string {
  return String(Math.round(value * 100) / 100);
}

function fontSizeLabel(sizePt: number | null): string {
  if (sizePt === null) return "";
  const named = FONT_SIZE_NAMES.find(([pt]) => pt === sizePt);
  return named ? `${named[1]}（${sizePt}磅）` : `${sizePt}磅`;
}

/** 首行缩进：字符缩进优先（负值为悬挂）；字符缩进读不到而磅值不为 0 按磅显示；为 0 显示「无首行缩进」；都读不到则省去。 */
function indentLabel(style: VstoStyleInfo): string {
  const chars = style.first_line_indent_chars;
  if (chars !== null && chars !== 0) {
    return `${chars < 0 ? "悬挂" : "首行"}缩进 ${styleNumber(Math.abs(chars))} 字符`;
  }
  if (chars === null) {
    const points = style.first_line_indent_pt;
    if (points === null) return "";
    if (points !== 0) return `${points < 0 ? "悬挂" : "首行"}缩进 ${styleNumber(Math.abs(points))} 磅`;
  }
  return "无首行缩进";
}

function lineSpacingLabel(style: VstoStyleInfo): string {
  const points = style.line_spacing_pt;
  switch (style.line_spacing_rule) {
    case "single":
      return "单倍行距";
    case "one_point_five":
      return "1.5 倍行距";
    case "double":
      return "2 倍行距";
    case "multiple":
      // multiple 的磅值是 12 × 倍数：最多保留一位小数
      return points === null ? "" : `${styleNumber(Math.round((points / 12) * 10) / 10)} 倍行距`;
    case "exactly":
      return points === null ? "" : `固定值 ${styleNumber(points)} 磅`;
    case "at_least":
      return points === null ? "" : `最小值 ${styleNumber(points)} 磅`;
    default:
      return "";
  }
}

/** 一种样式的一行：`正文：宋体 / Times New Roman · 小四（12磅） · 首行缩进 2 字符 · 1.5 倍行距`；读不到的节省去。 */
function styleLine(name: string, style: VstoStyleInfo): string {
  const parts = [
    [style.font_far_east, style.font_ascii]
      .filter((item): item is string => typeof item === "string" && item !== "")
      .join(" / "),
    fontSizeLabel(style.size_pt),
    indentLabel(style),
    lineSpacingLabel(style),
  ];
  if (style.bold === true) parts.push("加粗");
  return `${name}：${parts.filter(Boolean).join(" · ")}`;
}

/** 插件回的 data 宽松校验：正文与标题都没有就当作读取失败。 */
function normalizeStyleDescription(data: unknown): VstoStyleDescription | null {
  if (!data || typeof data !== "object") return null;
  const source = data as Partial<VstoStyleDescription>;
  const headings = (Array.isArray(source.headings) ? source.headings : []).filter(
    (item) => item && typeof item === "object",
  );
  const normal = source.normal && typeof source.normal === "object" ? source.normal : null;
  if (!normal && !headings.length) return null;
  const preset =
    source.preset && typeof source.preset === "object"
      ? { available: source.preset.available === true, has_body: source.preset.has_body === true }
      : null;
  return { normal, headings, preset };
}

const styleGate = reactive({
  open: false,
  loading: false,
  failed: false,
  description: null as VstoStyleDescription | null,
  opening: false,
  applying: false,
  notice: "",
  noticeTone: "ok" as "ok" | "error",
});
const styleGateLines = computed(() => {
  const description = styleGate.description;
  if (!description) return [];
  const lines: string[] = [];
  if (description.normal) lines.push(styleLine("正文", description.normal));
  description.headings.forEach((heading, index) => {
    const level = Number.isInteger(heading.level) && heading.level > 0 ? heading.level : index + 1;
    lines.push(styleLine(`标题 ${level}`, heading));
  });
  return lines;
});
const canDescribeStyles = computed(() => bridge.hasCapability(VSTO_CAPABILITY.styleDescribe));
/** 旧插件没有 style.window.open：不给「打开样式设置」，改为正文后面的一句指引。 */
const canOpenStyleSettings = computed(() => bridge.hasCapability(VSTO_CAPABILITY.styleWindowOpen));
/** 「套用常用设置」：插件带 style.preset.apply 且 describe 回的 preset.available 为 true；describe 没回来之前不显示。 */
const canApplyStylePreset = computed(
  () =>
    bridge.hasCapability(VSTO_CAPABILITY.stylePresetApply) &&
    !styleGate.loading &&
    !styleGate.failed &&
    styleGate.description?.preset?.available === true,
);
let styleGateResolve: ((proceed: boolean) => void) | null = null;
let styleGateLoadSeq = 0; // 面板关闭或重新读取后，晚到的旧结果不再更新面板
let styleGateApplySeq = 0;
/** 这一页上章节行上的「写入 Word」是否已经过「行上提示 → 开始写入」：有过之后，再点行上的按钮直接写；
 *  点「取消」不记，下一次点仍然提示。统一写入按钮那次「开始写入」不算数（它本来就每次都提示）。 */
let styleGateRowWriteStarted = false;

function setStyleGateNotice(text: string, tone: "ok" | "error") {
  styleGate.notice = text;
  styleGate.noticeTone = tone;
}

/** 失败回显以插件给的 error（或桥超时那句）为准：不是以 prefix 开头的才在前面补上；句末没有「。」才补一个。 */
function styleFailureText(prefix: string, reason: string): string {
  const source = reason.trim() || "未知错误";
  const text = source.startsWith(prefix) ? source : `${prefix}${source}`;
  return text.endsWith("。") ? text : `${text}。`;
}

/** 读当前文档样式（面板打开时、「重新读取」、「套用常用设置」成功后各一次）；15 秒没回复由桥超时，按失败显示。 */
async function loadDocumentStyles() {
  if (!canDescribeStyles.value) return;
  const seq = ++styleGateLoadSeq;
  styleGate.loading = true;
  styleGate.failed = false;
  styleGate.description = null;
  try {
    const result = await bridge.describeStyles();
    if (seq !== styleGateLoadSeq) return;
    const description = result.success ? normalizeStyleDescription(result.data) : null;
    if (!description) {
      styleGate.failed = true;
      return;
    }
    styleGate.description = description;
  } catch {
    if (seq !== styleGateLoadSeq) return;
    styleGate.failed = true;
  } finally {
    if (seq === styleGateLoadSeq) styleGate.loading = false;
  }
}

function openStyleGate() {
  styleGate.notice = "";
  styleGate.open = true;
  void loadDocumentStyles();
}

function closeStyleGate(proceed: boolean) {
  styleGate.open = false;
  styleGateLoadSeq += 1;
  styleGateApplySeq += 1;
  const settle = styleGateResolve;
  styleGateResolve = null;
  if (settle) settle(proceed);
}

/** 写入 Word 之前的样式提示，返回能不能接着写。kind="all"（统一写入按钮）每次都提示；
 *  kind="row"（章节行上的「写入 Word」）同一页面只提示到用户点了一次「开始写入」为止。不在 Word 插件环境里
 *  （浏览器直接打开）不提示。各入口都在 withBusy 之前调用：点「取消」时什么都不会发生。 */
async function ensureStylesBeforeWrite(kind: "all" | "row"): Promise<boolean> {
  if (!bridge.available.value) return true;
  if (styleGate.open) return false; // 面板已经开着：等用户处理那一次，这次的点击不写入
  if (kind === "row" && styleGateRowWriteStarted) return true;
  openStyleGate();
  const proceed = await new Promise<boolean>((resolve) => {
    styleGateResolve = resolve;
  });
  if (kind === "row" && proceed) styleGateRowWriteStarted = true;
  return proceed;
}

function onStyleGateCancel() {
  closeStyleGate(false);
}

function onStyleGateStart() {
  closeStyleGate(true);
}

/** 打开插件的「标题及正文格式设置」窗口（10 秒超时）；面板不关。 */
async function onStyleGateOpenSettings() {
  if (styleGate.opening) return;
  styleGate.opening = true;
  try {
    const result = await bridge.openStyleSettings();
    if (!styleGate.open) return;
    if (result.success) {
      setStyleGateNotice(STYLE_GATE_OPENED, "ok");
    } else {
      setStyleGateNotice(`${styleFailureText("打开样式设置窗口失败：", result.error || "")}${STYLE_GATE_OPEN_FAILED_SUFFIX}`, "error");
    }
  } catch (error) {
    if (!styleGate.open) return;
    // 超时 / 桥不可用：沿用桥给的报错句
    const reason = error instanceof Error && error.message ? error.message : "";
    setStyleGateNotice(`${styleFailureText("打开样式设置窗口失败：", reason)}${STYLE_GATE_OPEN_FAILED_SUFFIX}`, "error");
  } finally {
    styleGate.opening = false;
  }
}

/** 把插件保存的常用设置套到当前文档的样式定义上（30 秒超时），期间按钮不可点；成功后自动重新读取一次样式。 */
async function onStyleGateApplyPreset() {
  if (styleGate.applying) return;
  styleGate.applying = true;
  const seq = ++styleGateApplySeq;
  try {
    const result = await bridge.applyStylePreset();
    if (!styleGate.open || seq !== styleGateApplySeq) return;
    const data = result.data;
    if (!result.success) {
      // no_preset：插件给的是完整的一句（「还没有保存过常用设置。请在…」），原样显示；其余按通则补前缀、补句号
      const noPreset = result.code === "no_preset" ? (result.error || "").trim() : "";
      setStyleGateNotice(noPreset || styleFailureText("套用常用设置失败：", result.error || ""), "error");
      return;
    }
    const levels = Array.isArray(data?.heading_levels)
      ? data.heading_levels.filter((level) => typeof level === "number")
      : [];
    const bodyApplied = data?.body_applied === true;
    const headingText = levels.length ? `标题 ${levels.join("、")}` : "";
    let text: string;
    if (headingText && bodyApplied) {
      text = `已套用常用设置：${headingText}、正文。`;
    } else if (headingText) {
      text = `已套用常用设置里的${headingText}。这份常用设置不含正文格式，正文样式没有变；要连正文一起套用，请在样式设置窗口里设好后点「设为常用设置」。`;
    } else if (bodyApplied) {
      text = "已套用常用设置：正文。";
    } else {
      text = "这份常用设置里没有勾选任何标题级别，也不含正文格式，没有套用任何样式。";
    }
    setStyleGateNotice(text, "ok");
    await loadDocumentStyles();
  } catch (error) {
    if (!styleGate.open || seq !== styleGateApplySeq) return;
    const reason = error instanceof Error && error.message ? error.message : "";
    setStyleGateNotice(styleFailureText("套用常用设置失败：", reason), "error");
  } finally {
    styleGate.applying = false;
  }
}

/** 「重新写入 Word」批量动作（决策 31）：锚点重建到当前光标，按权威清单顺序重写待写入章节
 *（不调 LLM、不计费，复用既有逐章写入；亦覆盖"换一份新 Word 文档整本重写"场景）。
 * 统一写入按钮每次点都先过样式提示（提示在 withBusy 之前：点「取消」不建锚点、不发写入消息）。 */
function onRewriteAllSections() {
  if (!wizard.value || taskRunning.value || busy.value || !bridge.available.value) return;
  void (async () => {
    if (!(await ensureStylesBeforeWrite("all"))) return;
    await rewriteAllSections();
  })();
}

async function rewriteAllSections() {
  void withBusy("writing", async () => {
    const rows = await listLatestSections(wizard.value!.id);
    const writable = rows.filter((row) => row.status === "generated");
    if (!writable.length) {
      pageError.value = "没有待写入的章节";
      return;
    }
    const anchored = await bridge.createBookmark(ANCHOR_BOOKMARK);
    if (!anchored.success) {
      throw new Error(anchored.error || "创建插入锚点失败，请先在 Word 中点击插入起始位置后重试");
    }
    anchorLost.value = false;
    pushLog("info", `开始重新写入 ${writable.length} 章（不调用 AI、不计费）`);
    for (const row of writable) {
      if (anchorLost.value) break; // 锚点失效时停下，走「重新定位插入点」恢复
      await writeSectionForRow(row.task_id, row.node_id);
    }
  });
}

// =============================================================== 装配与生命周期

async function bootstrap() {
  loading.value = true;
  refreshWallet();
  beginBridgeConnect();
  try {
    access.value = await getWizardAccess();
    if (!access.value.enabled) return;
    // 决策 27：入口=项目列表页，不再自动恢复最近活动向导
    view.value = "list";
    await loadProjectList();
  } catch {
    /* 列表加载失败：留在列表态显示错误 */
  } finally {
    loading.value = false;
  }
}

async function resumeWriting() {
  if (!wizard.value) return;
  try {
    const latest = await getLatestWritingTask(wizard.value.id);
    trackTask(latest);
  } catch {
    /* 没有撰写任务：正常展示选择界面 */
  }
}

/** 清空页面的全部本地向导状态（切向导前调用，防旧向导数据残留显示）。 */
function resetLocalState() {
  stopTenderPoll();
  stopMaterialPoll();
  stopTaskStream();
  stopTaskPoll();
  tenderDocs.value = [];
  materials.value = [];
  questionnaire.value = [];
  for (const key of Object.keys(answerDrafts)) delete answerDrafts[key];
  supplementForQuestion.value = "";
  supplementInfo.value = "";
  supplementMaterialIds.value = [];
  supplementBindings.value = {};
  savedAtText.value = "";
  followupSkipNotice.value = "";
  reqActionError.value = "";
  genOptions.parts = ["technical"];
  genOptions.word_count = null;
  genOptions.charts = true;
  genOptions.fig_mode = "bidfig";
  genWordInput.value = "";
  genOptionsError.value = "";
  qaQuestion.value = "";
  qaHistory.value = [];
  specNodes.value = [];
  specDirty.value = false;
  specActionError.value = "";
  specNotice.value = "";
  reviseInstruction.value = "";
  selectedNodes.value = new Set();
  pickCollapsed.value = new Set();
  pickInitializedFor.value = "";
  taskId.value = "";
  task.value = null;
  sections.value = [];
  sectionsReady.value = false;
  repicking.value = false;
  writtenInWord.value = new Set();
  eventLog.value = [];
  awaitingWrite.value = [];
  writingNode.value = "";
  writeError.value = "";
  anchorLost.value = false;
  pageError.value = "";
}

onMounted(bootstrap);
onUnmounted(() => {
  clearBridgeConnectTimer();
  if (styleGateResolve) closeStyleGate(false); // 面板开着时页面被关：未决的那次确认按「不写入」收尾
  stopTenderPoll();
  stopMaterialPoll();
  stopTaskStream();
  stopTaskPoll();
});
</script>

<template>
  <div class="wizard-page">
    <div class="brand-line" />
    <header class="panel-header">
      <img :src="logoUrl" alt="标书审查智能体" class="panel-logo">
      <div class="account-strip" :aria-label="billingStore.privateCloud ? '企业剩余次数' : '账户余额'">
        <template v-if="billingStore.privateCloud">
          <span
            class="metric-pill"
            :style="{ '--pill-icon': `url(${iconWallet})` }"
            title="AI 剩余次数（企业共享次数池，检查/查重/暗标/生成/润色等每个任务消耗 1 次）"
          >
            <span>AI 剩余 {{ billingStore.loading && !billingStore.wallet ? "--" : formatMetric(billingStore.rechargeBalance) }} 次</span>
          </span>
          <span
            class="metric-pill"
            :style="{ '--pill-icon': `url(${iconPoints})` }"
            title="OCR 剩余次数（企业共享次数池，每次图片文字识别消耗 1 次）"
          >
            <span>OCR 剩余 {{ billingStore.loading && !billingStore.wallet ? "--" : formatMetric(billingStore.giftBalance) }} 次</span>
          </span>
        </template>
        <template v-else>
          <span class="metric-pill" :style="{ '--pill-icon': `url(${iconWallet})` }">
            <span>{{ billingStore.loading && !billingStore.wallet ? "--" : formatMetric(billingStore.balanceWen) }}积分</span>
          </span>
          <span class="metric-pill" :style="{ '--pill-icon': `url(${iconPoints})` }">
            <span>{{ billingStore.loading && !billingStore.wallet ? "--" : formatMetric(billingStore.points) }}豆</span>
          </span>
          <RechargeEntry />
        </template>
      </div>
    </header>

    <section class="blind-card hero-card">
      <div class="hero-head">
        <div class="section-kicker">WORD · 四阶段智能撰写</div>
        <div class="hero-head-actions">
          <button
            type="button"
            class="hero-action"
            :class="{ active: showGuide }"
            @click="showGuide = !showGuide"
          >{{ showGuide ? "收起操作指引" : "完整操作指引" }}</button>
          <button
            v-if="view === 'wizard' && wizard"
            type="button"
            class="hero-action"
            :disabled="Boolean(busy)"
            title="返回项目列表（进行中的撰写任务继续在云端执行，重进自动恢复）"
            @click="onBackToList"
          >项目列表</button>
        </div>
      </div>
      <h1>标书生成</h1>
      <p>基于招标文件与企业素材分四步成稿：步骤一 素材准备 → 步骤二 需求确认 → 步骤三 编写大纲 → 步骤四 逐章撰写，并按章写入当前 Word 文档；每章可单独重写或整体移除。本工具当前仅编写技术标书，商务标内容不在生成范围内。</p>
      <div class="document-state" :class="`state-${bridgeState}`">
        <span class="dot" />
        <span>{{ bridgeStateText }}</span>
        <span v-if="documentName" class="document-name" :title="documentName">{{ documentName }}</span>
        <button
          v-if="bridgeState === 'disconnected' && bridge.available.value"
          type="button"
          class="reconnect-btn"
          @click="reconnectDocument"
        >重新连接文档</button>
      </div>
      <div v-if="pageError" class="hero-error" role="alert">{{ pageError }}</div>
    </section>

    <!-- 完整操作指引（2026-10-25 用户需求）：hero 常驻入口随时展开，四步主流程 + 成稿后推荐顺序 + 常见问题 -->
    <section v-if="showGuide" class="card full-guide-card">
      <h3>标书生成 · 完整操作指引</h3>
      <p class="hint" style="margin:0 0 8px">前提：已安装标捷通插件并登录，在 Word 中打开「标书生成」进入本页；积分余额见右上角，AI 生成/审读按用量消耗积分。</p>
      <ol class="guide-steps">
        <li><b>步骤一 · 素材准备</b>：上传招标文件（必填，可多份）与公司素材（资质业绩、方案资料、历史标书模板等）。系统自动解析并建立素材索引，解析与索引完成前「下一步」不可点；历史标书会被识别为「历史模板」，生成大纲时参照其目录结构。</li>
        <li><b>步骤二 · 需求确认</b>：①先填「生成要求」——字数必填、选择是否配图；②点「开始检查」，AI 对照招标要求检查素材并向你提问，逐条作答（可直接采纳建议答案，也可改为实际情况）；③逐条确认「应答口径」；④其他要求写入「额外的需求」（可选）。需求变化后可点「再次检查」让 AI 复查。</li>
        <li><b>步骤三 · 编写大纲</b>：生成前可选「目录层数」（2-6 级，默认 4 级）；AI 生成目录、每章摘要与图表规划；可拖拽调整章节顺序、编辑内容，或用一句话让「AI 修改」调整。点「下一步：逐章撰写（确认大纲）」时系统会核对技术类评分项是否都有章节响应——有漏项会提示补章（可用 AI 修改或手动添加），补齐后才能确认。</li>
        <li><b>步骤四 · 逐章撰写</b>：点「开始撰写」前先在 Word 中点好要开始插入的位置（锚点）；流程固定为全文生成 → 推荐先「AI 审读优化全稿」→ 再统一写入 Word。撰写在云端进行，可离开页面，重新进入自动恢复进度。</li>
      </ol>
      <p class="guide-sub"><b>成稿后推荐顺序</b>：①「AI 审读优化全稿」——AI 通读全文找出影响得分的问题并自动修订重点章节（消耗积分，提交前先出预估）；②机检不合格项（图表编号、占位、失效引用、措辞红线等）系统已自动修复并复检，质检报告只呈现合格状态；③「写入 Word」统一输出，写入后每章可单独重写、替换或移除；④「复制全稿文本」可粘贴到任意编辑器继续加工。</p>
      <p class="guide-sub"><b>常见问题</b>：页面与 Word 断开→点「重新连接文档」；想把已写入内容挪到别的位置→「移除全部 AI 内容」（一次 Ctrl+Z 可整体恢复），再到目标位置「重新写入 Word」；某章不满意→在该章节上点「重生成」，完成后用「替换 Word 中本章」更新旧章。</p>
    </section>

    <div v-if="loading" class="wiz-loading">正在进入标书生成…</div>

    <template v-else-if="access && !access.enabled">
      <section class="guide-card">
        <h2>标书生成功能即将开放</h2>
        <p>四阶段智能编写向导（素材准备 → 需求确认 → 编写大纲 → 逐章撰写）正在内测中，敬请期待。</p>
      </section>
    </template>

    <!-- ==================================================== 项目列表（§4.0 入口） -->
    <template v-else-if="view === 'list'">
      <section class="stage-panel">
        <div class="card">
          <h3>新建标书生成项目</h3>
          <div class="new-project-row">
            <input
              v-model="newListName"
              type="text"
              maxlength="200"
              placeholder="项目名称（可选，默认「标书生成 + 日期」，上传招标文件后自动改用文件名）"
              :disabled="Boolean(busy)"
              @keydown.enter="onCreateProject"
            >
            <button type="button" class="primary" :disabled="Boolean(busy)" @click="onCreateProject">
              {{ busy === "create" ? "创建中…" : "新建项目" }}
            </button>
          </div>
          <p class="hint">AI 将分四步引导你完成：步骤一 素材准备（上传招标文件与公司素材）→ 步骤二 需求确认 → 步骤三 编写大纲 → 步骤四 逐章撰写并写入 Word。仅编写技术标书，商务标内容请线下编制。</p>
        </div>

        <div class="card">
          <h3>进行中{{ projectList ? `（${projectList.active.length}）` : "" }}</h3>
          <p v-if="projectList && !projectList.active.length" class="hint">还没有进行中的标书生成项目，先新建一个吧。</p>
          <ul v-else class="project-list">
            <li v-for="item in projectList?.active || []" :key="item.wizard_id" class="project-row">
              <template v-if="renaming && renaming.wizardId === item.wizard_id">
                <input
                  v-model="renaming.name"
                  class="rename-input"
                  maxlength="200"
                  :disabled="busy === 'rename'"
                  @keydown.enter="saveRename"
                  @keydown.esc="renaming = null"
                >
                <button type="button" class="link-btn" :disabled="Boolean(busy)" @click="saveRename">保存</button>
                <button type="button" class="link-btn" :disabled="Boolean(busy)" @click="renaming = null">取消</button>
              </template>
              <template v-else>
                <div class="project-main" :title="`继续：${item.project_name}`" @click="onOpenProject(item)">
                  <span class="doc-name">{{ item.project_name }}</span>
                  <Tag color="default">{{ STAGE_TITLES[item.stage] || item.stage }}</Tag>
                  <Tag v-if="isWriting(item)" color="blue">撰写中</Tag>
                </div>
                <span class="project-meta">
                  <span class="project-time">{{ formatTime(item.updated_at) }}</span>
                </span>
                <span class="project-actions">
                  <button type="button" class="link-btn" :disabled="Boolean(busy)" @click="onOpenProject(item)">继续</button>
                  <button type="button" class="link-btn" :disabled="Boolean(busy)" @click="startRename(item)">重命名</button>
                  <button type="button" class="link-btn danger" :disabled="Boolean(busy) || isWriting(item)" @click="onArchiveProject(item)">归档</button>
                </span>
              </template>
            </li>
          </ul>
        </div>

        <div v-if="projectList && projectList.archived.length" class="card">
          <button type="button" class="link-btn archived-toggle" @click="archivedExpanded = !archivedExpanded">
            已归档（{{ projectList.archived.length }}）{{ archivedExpanded ? "▲ 收起" : "▼ 展开" }}
          </button>
          <ul v-if="archivedExpanded" class="project-list">
            <li v-for="item in projectList.archived" :key="item.wizard_id" class="project-row archived">
              <div class="project-main">
                <span class="doc-name">{{ item.project_name }}</span>
                <Tag color="default">{{ STAGE_TITLES[item.stage] || item.stage }}</Tag>
              </div>
              <span class="project-meta">
                <span v-if="item.tender_filename" class="project-tender" :title="item.tender_filename">{{ item.tender_filename }}</span>
                <span class="project-time">{{ formatTime(item.updated_at) }}</span>
              </span>
              <span class="project-actions">
                <button type="button" class="link-btn" :disabled="Boolean(busy)" @click="onRestoreProject(item)">恢复</button>
                <button type="button" class="link-btn danger" :disabled="Boolean(busy)" @click="onDeleteProject(item)">删除</button>
              </span>
            </li>
          </ul>
          <p class="hint">恢复＝回到归档前进度继续生成；删除＝素材与生成产物永久清除、不可恢复（已消耗积分不退）。</p>
        </div>
      </section>
    </template>

    <template v-else-if="wizard">
      <nav class="stage-bar">
        <button
          v-for="(stage, index) in STAGES"
          :key="stage.key"
          type="button"
          class="stage-item"
          :class="{ active: index === stageIndex, done: index < stageIndex }"
          :disabled="index >= stageIndex + 1 && (index >= 3 ? !wizard.spec_confirmed_at : index > stageIndex)"
          :title="stage.hint"
          @click="gotoStage(index)"
        >
          <span class="stage-no">{{ index < stageIndex ? "✓" : index + 1 }}</span>
          <span>{{ stage.title }}</span>
          <StatusDot v-if="index === stageIndex && stageLive" tone="running" class="stage-live-dot" />
        </button>
      </nav>

      <!-- 2026-10-25 步骤指引：当前阶段标题头（步骤一~四 + 推荐操作顺序 + 进度），随 stage-bar 同步 -->
      <header class="stage-head">
        <h2>
          <span class="step-tag">步骤{{ STEP_WORDS[stageIndex] }}</span>
          {{ STAGES[stageIndex].title }}
          <span class="step-progress">第 {{ stageIndex + 1 }} / {{ STAGES.length }} 步</span>
        </h2>
        <p class="stage-guide">{{ STAGES[stageIndex].guide }}</p>
      </header>

      <!-- ==================================================== 阶段 1：素材准备 -->
      <section v-if="stageIndex === 0" class="stage-panel">
        <!-- 2026-10-23 商务屏蔽：第一步就向用户注明本工具仅生成技术标书 -->
        <div class="tech-only-notice" role="note">
          <strong>本工具当前仅编写「技术标书」。</strong>
          商务标内容（企业资质证书、业绩证明、财务报表、纳税社保证明、报价与商务条款等）不在 AI 生成范围内，
          请线下自行编制；素材准备阶段也无需上传此类商务材料。
        </div>
        <div class="card">
          <h3>① 招标文件（必传一份，可多份）</h3>
          <div v-for="doc in tenderDocs" :key="doc.id" class="doc-line">
            <span class="doc-name">{{ doc.original_filename }}</span>
            <StatusDot :tone="tenderDocStatus(doc).tone">{{ tenderDocStatus(doc).text }}</StatusDot>
            <button
              type="button"
              class="link-btn"
              :disabled="tenderUploading || Boolean(busy)"
              @click="onDeleteTenderDocument(doc.id)"
            >删除</button>
          </div>
          <label class="upload-btn" :class="{ disabled: tenderUploading || Boolean(busy) }">
            {{
              tenderUploading
                ? "上传中…"
                : tenderDocs.length
                  ? "继续添加招标文件（补遗 / 澄清等，可多选）"
                  : "点击上传招标文件（PDF / Word .docx / Excel .xlsx，可多选）"
            }}
            <input type="file" multiple accept=".pdf,.docx,.xlsx" hidden :disabled="tenderUploading || Boolean(busy)" @change="onUploadTender">
          </label>
          <p class="hint">支持多份招标文件（正文、补遗书、澄清/修改文件等），格式 PDF / Word（.docx）/ Excel（.xlsx），暂不支持旧版 .doc / .xls；AI 解读将合并全部文件内容。</p>
        </div>

        <div v-if="tenderReady" class="card">
          <h3>AI 招标解读</h3>
          <template v-if="analysis">
            <table v-if="analysisBasicEntries.length" class="kv-table">
              <tbody>
                <tr v-for="[key, value] in analysisBasicEntries" :key="key">
                  <th :title="key">{{ basicFieldLabel(key) }}</th>
                  <td>{{ value }}</td>
                </tr>
              </tbody>
            </table>
            <div v-if="analysisRequirements.length" class="analysis-group">
              <strong>关键要求</strong>
              <ul class="analysis-reqs">
                <li v-for="(item, index) in analysisRequirements" :key="index">{{ item }}</li>
              </ul>
            </div>
            <div v-if="analysisScoring.length" class="analysis-group">
              <strong>评分标准</strong>
              <ul class="analysis-reqs">
                <li v-for="(item, index) in analysisScoring" :key="index">{{ item }}</li>
              </ul>
            </div>
            <!-- 23 号 O2：评分台账（结构化得分点，含分值）——大纲按此映射章节，完成后出覆盖矩阵 -->
            <div v-if="analysisScoringItems.length" class="analysis-group">
              <strong>评分台账（大纲将逐项响应）</strong>
              <ul class="analysis-reqs score-items">
                <li v-for="(item, index) in analysisScoringItems" :key="index">
                  <span class="score-title">{{ item.title }}</span>
                  <span v-if="item.isBusiness" class="score-weight">商务</span>
                  <span v-if="item.weight" class="score-weight">{{ item.weight }}</span>
                  <span v-if="item.criteria" class="score-criteria">{{ item.criteria }}</span>
                </li>
              </ul>
            </div>
            <!-- 批次五 E4：废标条款结构化两行（要点短语 + 具体要求）；存量平铺数据经出参归一后同构展示 -->
            <div v-if="analysisRejection.length" class="analysis-group">
              <strong>废标风险条款</strong>
              <ul class="analysis-reqs score-items">
                <li v-for="(item, index) in analysisRejection" :key="index">
                  <span class="score-title">{{ item.title }}</span>
                  <span v-if="item.requirement" class="score-criteria">{{ item.requirement }}</span>
                </li>
              </ul>
            </div>
            <div v-if="suggestedMaterials.length" class="analysis-suggest">
              <strong>根据招标要素建议补充：</strong>
              <span
                v-for="(item, index) in suggestedMaterials"
                :key="index"
                class="suggest-chip"
                :title="item.reason || ''"
              >{{ item.name }}</span>
            </div>
            <p
              v-if="!analysisBasicEntries.length && !analysisRequirements.length && !analysisScoring.length && !analysisRejection.length && !suggestedMaterials.length"
              class="hint"
            >解读结果较简略，可直接进入下一步。</p>
            <button type="button" class="link-btn" :disabled="Boolean(busy)" @click="onAnalyzeTender">重新解读</button>
            <div v-if="busy === 'analysis'" class="status-row">
              <StatusDot tone="running">正在重新通读招标文件，更新解读结果…</StatusDot>
            </div>
          </template>
          <template v-else>
            <p class="hint">解读招标要素（项目/预算/截止/关键要求），并给出建议补充的素材清单，帮你把素材备齐。</p>
            <button type="button" class="primary" :disabled="Boolean(busy)" @click="onAnalyzeTender">AI 解读招标文件</button>
            <div v-if="busy === 'analysis'" class="status-row">
              <StatusDot tone="running">正在通读招标文件，提取项目信息、关键要求与评分标准…</StatusDot>
              <span class="hint" style="margin:0">处理期间请保持页面打开</span>
            </div>
          </template>
        </div>

        <div class="card">
          <h3>② 公司素材（素材池）<StatusDot v-if="materialPoolStatus" :tone="materialPoolStatus.tone" class="h3-dot">{{ materialPoolStatus.text }}</StatusDot></h3>
          <div class="material-summary">
            <span>已索引 {{ indexSummary.indexed }}</span>
            <span v-if="indexSummary.indexing">索引中 {{ indexSummary.indexing }}</span>
            <span v-if="indexSummary.failed" class="danger">失败 {{ indexSummary.failed }}</span>
          </div>
          <div class="src-tabs">
            <button type="button" :class="{ active: materialSource === 'local' }" @click="materialSource = 'local'">本地上传</button>
            <button type="button" :class="{ active: materialSource === 'client' }" @click="materialSource = 'client'; loadClientMaterials()">从客户端选取</button>
          </div>

          <template v-if="materialSource === 'local'">
            <div class="local-cat-row">
              <span class="local-cat-label">素材分类</span>
              <select v-model="localCategory" :disabled="materialUploading || Boolean(busy)">
                <option v-for="option in CATEGORY_OPTIONS" :key="option.id" :value="option.id">{{ option.name }}</option>
              </select>
            </div>
            <label class="upload-btn" :class="{ disabled: materialUploading || Boolean(busy) }">
              {{ materialUploading ? uploadProgressText || "上传中…" : "点击上传素材（可多选）" }}
              <input type="file" multiple accept=".pdf,.docx,.xlsx,.md,.markdown,.png,.jpg,.jpeg,.bmp,.webp" hidden :disabled="materialUploading || Boolean(busy)" @change="onUploadMaterials">
            </label>
            <p class="hint">支持 PDF / Word（.docx）/ Excel（.xlsx）/ 图片（PNG、JPG 等），图片将自动 OCR 识别文字后建立索引；暂不支持旧版 .doc / .xls，请另存为 .docx / .xlsx 后上传。</p>
          </template>

          <template v-else>
            <div v-if="clientError" class="client-error">
              {{ clientError }}
              <button v-if="clientUnavailable" type="button" class="link-btn" :disabled="clientLoading || Boolean(busy)" @click="loadClientMaterials">重试</button>
            </div>
            <template v-if="!clientUnavailable">
              <div class="cat-chips">
                <button
                  type="button"
                  class="cat-chip"
                  :class="{ active: clientCategory === '' }"
                  :disabled="clientLoading || clientUploading"
                  @click="onClientCategoryChange('')"
                >全部</button>
                <button
                  v-for="category in CLIENT_CATEGORIES"
                  :key="category.id"
                  type="button"
                  class="cat-chip"
                  :class="{ active: clientCategory === category.id }"
                  :disabled="clientLoading || clientUploading"
                  @click="onClientCategoryChange(category.id)"
                >{{ category.name }}</button>
              </div>
              <p v-if="clientLoading" class="hint">正在读取客户端素材库…</p>
              <p v-else-if="!clientItems.length && !clientError" class="hint">该分类下暂无素材。可先在标捷通客户端的素材库里添加。</p>
              <ul v-else class="client-list">
                <li v-for="item in clientItems" :key="item.id" class="client-row" :class="{ checked: clientChecked.has(String(item.id)) }">
                  <label class="radio">
                    <input
                      type="checkbox"
                      :checked="clientChecked.has(String(item.id))"
                      :disabled="clientUploading"
                      @change="toggleClientItem(String(item.id))"
                    >
                    <span class="doc-name">{{ item.original_filename || item.url }}</span>
                  </label>
                  <Tag v-if="item.classify_name" color="default">{{ item.classify_name }}</Tag>
                </li>
              </ul>
              <div class="stage-actions">
                <button type="button" class="ghost" :disabled="clientLoading || clientUploading" @click="loadClientMaterials">刷新列表</button>
                <button
                  type="button"
                  class="primary"
                  :disabled="!clientChecked.size || clientUploading || Boolean(busy)"
                  @click="onUploadFromClient"
                >
                  {{ clientUploading ? `上传中 ${clientProgress.done}/${clientProgress.total}…` : `上传所选素材（${clientChecked.size} 份）` }}
                </button>
              </div>
            </template>
          </template>

          <ul class="material-list">
            <li v-for="item in materials" :key="item.id" class="material-row">
              <span class="doc-name">{{ item.original_filename }}</span>
              <Tag v-if="item.category" color="default">{{ item.category }}</Tag>
              <StatusDot :tone="materialStatus(item).tone">{{ materialStatus(item).text }}</StatusDot>
              <!-- 部分索引（33 号 §1.3）：后端到单素材上限即停，其后内容未参与生成——必须让用户看见 -->
              <Tag v-if="materialTruncationNote(item)" color="orange" :title="materialTruncationHint(item)">部分索引</Tag>
              <button v-if="item.index_status === 'indexed'" type="button" class="link-btn" @click="viewMaterialIndex(item)">查看索引</button>
              <button v-if="item.index_status === 'failed'" type="button" class="link-btn" @click="reindexFailed(item)">重试索引</button>
              <button type="button" class="link-btn danger" @click="removeMaterial(item)">删除</button>
            </li>
          </ul>
          <div v-if="wizard.requirements_stale" class="stale-tip">素材已变化：进入需求确认后请重新检查素材。</div>
        </div>

        <div class="stage-actions">
          <button
            type="button"
            class="primary"
            :disabled="Boolean(requirementGateText) || Boolean(busy)"
            :title="requirementGateText || '进入需求确认'"
            @click="gotoStage(1)"
          >
            {{ requirementGateText || "下一步：需求确认" }}
          </button>
        </div>
      </section>

      <!-- ==================================================== 阶段 2：需求确认 -->
      <section v-else-if="stageIndex === 1" class="stage-panel">
        <input
          ref="supplementInput"
          type="file"
          multiple
          accept=".pdf,.docx,.doc,.xlsx,.md,.markdown,.png,.jpg,.jpeg,.bmp,.webp"
          hidden
          :disabled="Boolean(busy)"
          @change="onSupplementFilesChange"
        >
        <div v-if="wizard.requirements_stale" class="stale-tip">
          <template v-if="wizard.requirements !== null">
            素材已变化：现有问答保留，点「再次检查」让 AI 基于新素材发起下一轮提问。
          </template>
          <template v-else>
            素材或招标文件已变化，当前问题基于旧素材。
            <button type="button" class="link-btn" :disabled="Boolean(busy)" @click="onGenerateQuestionnaire">重新检查素材</button>
          </template>
        </div>

        <!-- 生成要求（决策 38-42）：编写需求里固定的三项硬约束，随「保存作答」一并保存；字数在进入编写大纲时必填 -->
        <div class="card gen-card">
          <h3>① 生成要求（字数必填<em class="req-mark" title="进入编写大纲前必填">*</em>）</h3>
          <p class="hint" style="margin:0 0 10px">决定大纲的内容范围、总篇幅与是否配图。随「保存作答」一并保存；修改后已生成的大纲会标记为基于旧需求，需重新生成。</p>
          <div class="gen-row">
            <span class="gen-label">生成内容</span>
            <div class="gen-field gen-inline">
              <!-- 2026-10-23 商务屏蔽：固定技术应标，不再提供商务勾选 -->
              <span class="gen-fixed">{{ GEN_TECHNICAL_ONLY }}</span>
            </div>
          </div>
          <div class="gen-row">
            <span class="gen-label">字数要求 <em class="req-mark" title="进入编写大纲前必填">*</em></span>
            <div class="gen-field">
              <div class="gen-presets">
                <button
                  v-for="preset in GENERATION_WORD_COUNT_PRESETS"
                  :key="preset"
                  type="button"
                  class="chip"
                  :class="{ active: genOptions.word_count === preset }"
                  :disabled="Boolean(busy)"
                  @click="pickWordPreset(preset)"
                >{{ formatWordCount(preset) }}</button>
              </div>
              <div class="gen-word-input">
                <input
                  ref="genWordInputEl"
                  v-model.number="genWordInput"
                  type="number"
                  :min="GENERATION_WORD_COUNT_MIN"
                  :max="GENERATION_WORD_COUNT_MAX"
                  step="1000"
                  placeholder="或手填字数，如 45000"
                  :disabled="Boolean(busy)"
                  :class="{ invalid: Boolean(genOptionsError || genWordCountError) }"
                  @input="onGenWordInput"
                >
                <span class="hint" style="margin:0">
                  <template v-if="genOptions.word_count != null && !genWordCountError">≈ {{ formatWordCount(genOptions.word_count) }}（所选内容合计）</template>
                  <template v-else>{{ formatWordCount(GENERATION_WORD_COUNT_MIN) }}～{{ formatWordCount(GENERATION_WORD_COUNT_MAX) }}</template>
                </span>
              </div>
              <p v-if="genOptionsError || genWordCountError" class="wiz-error" style="margin:4px 0 0">{{ genOptionsError || genWordCountError }}</p>
              <p v-else-if="genWordMaxHint" class="spec-at-limit" style="margin:4px 0 0">{{ genWordMaxHint }}</p>
            </div>
          </div>
          <div class="gen-row">
            <span class="gen-label">是否配图</span>
            <div class="gen-field gen-inline">
              <label class="radio"><input v-model="genOptions.charts" type="radio" name="gen-charts" :value="true" :disabled="Boolean(busy)">是（AI 按需规划表格/图示）</label>
              <label class="radio"><input v-model="genOptions.charts" type="radio" name="gen-charts" :value="false" :disabled="Boolean(busy)">否（全部文字表达）</label>
            </div>
          </div>
          <div v-if="genOptions.charts" class="gen-row">
            <span class="gen-label">图表引擎</span>
            <div class="gen-field gen-inline">
              <!-- 2026-10-24 用户反馈：废弃标准（mermaid）制图，固定新版渲染 -->
              <span class="gen-fixed">新版渲染（架构/流程/甘特/时序/占比/指标对比，版式更精美）</span>
            </div>
          </div>
          <p v-if="hasUnsavedGenOptions" class="hint" style="margin:6px 0 0;color:#d46b08">
            <template v-if="questionnaire.length">生成要求有未保存的修改，点「保存作答」或「进入编写大纲」时一并保存。</template>
            <template v-else>生成要求将在「开始检查」后随「保存作答」一并保存。</template>
          </p>
        </div>

        <div class="card">
          <h3>② 素材检查和需求确认</h3>
          <template v-if="!questionnaire.length">
            <p class="hint">AI 将检查您上传的素材，如有问题，AI 将向您提问并请您补充更多信息和素材（每个问题尽量附带素材依据的建议答案）。</p>
            <button type="button" class="primary" :disabled="Boolean(busy) || !tenderReady" @click="onGenerateQuestionnaire">开始检查</button>
            <div v-if="busy === 'questionnaire'" class="status-row">
              <StatusDot tone="running">正在对照招标要求检查素材，整理需要你确认的问题…</StatusDot>
              <span class="hint" style="margin:0">处理期间请保持页面打开</span>
            </div>
            <div v-if="busy === 'questionnaire'" class="q-skeleton" aria-hidden="true">
              <div v-for="n in 3" :key="n" class="q-skeleton-card">
                <div class="sk-line w60"></div>
                <div class="sk-line w90"></div>
                <div class="sk-line w40"></div>
              </div>
            </div>
          </template>
          <template v-else>
            <div class="req-toolbar">
              <button type="button" class="link-btn" :disabled="Boolean(busy)" @click="pickSupplementMaterials(null)">补充素材</button>
              <button type="button" class="ghost" :disabled="Boolean(busy) || !tenderReady" @click="onRecheck">再次检查</button>
              <span class="hint" style="margin:0">补充新素材后、或想让 AI 复查当前作答时点「再次检查」，AI 基于最新作答与素材判断是否继续提问（现有问答保留）。</span>
            </div>
            <div v-if="busy === 'recheck'" class="status-row">
              <StatusDot tone="running">正在结合新补充的素材重新检查…</StatusDot>
            </div>
            <div v-if="supplementProgressItems.length" class="supplement-progress">
              <div class="sp-head">
                <span>补充素材进展</span>
                <span class="hint" style="margin:0">{{ supplementAllIndexed ? "全部完成" : "解析与索引自动进行，完成后即可「再次检查」" }}</span>
              </div>
              <div v-for="item in supplementProgressItems" :key="item.id" class="sp-row">
                <span class="sp-name" :title="item.original_filename || ''">{{ item.original_filename }}</span>
                <StatusDot :tone="materialStatus(item).tone" :title="materialTruncationNote(item) ? materialTruncationHint(item) : undefined">{{ materialStatus(item).text }}</StatusDot>
                <button
                  v-if="item.index_status === 'failed'"
                  type="button"
                  class="link-btn"
                  :disabled="Boolean(busy)"
                  @click="reindexFailed(item)"
                >重试索引</button>
              </div>
              <p v-if="supplementAllIndexed" class="hint" style="margin:6px 0 0">新素材已全部索引完成，可点「再次检查」发起下一轮提问。</p>
              <p v-else-if="supplementHasFailed" class="hint" style="margin:6px 0 0">有素材索引失败：点「重试索引」重试，或回到素材准备阶段删除后重新上传。</p>
            </div>
            <p v-else-if="supplementInfo" class="hint">已补充素材：{{ supplementInfo }}。</p>
            <p v-if="reqActionError" class="wiz-error" style="margin:0 0 8px">{{ reqActionError }}</p>
            <template v-for="round in groupedRounds" :key="round.round">
              <h4 v-if="round.round > 1" class="round-head">第 {{ round.round }} 轮 · AI 追问</h4>
              <div v-for="group in round.groups" :key="`${round.round}-${group.topic}`" class="q-group">
              <h4>{{ group.topic }}</h4>
              <div v-for="question in group.items" :key="question.id" class="q-card">
                <div class="q-head">
                  <strong>{{ question.question }}</strong>
                  <Tag v-if="question.inferred" color="orange">推断，请确认</Tag>
                  <Tag v-if="ensureAnswerDraft(question).action === 'supplemented'" color="blue">已补充素材，待再次检查</Tag>
                </div>
                <p v-if="question.why" class="q-why">为什么问：{{ question.why }}</p>
                <p v-if="question.suggested_answer" class="q-suggest">
                  建议答案：{{ question.suggested_answer }}
                  <span v-if="question.source" class="q-source">（来源：{{ question.source }}）</span>
                </p>
                <div v-if="ensureAnswerDraft(question).action === 'supplemented'" class="q-supplement">
                  <div v-for="item in qSupplementItems(question.id)" :key="item.id" class="sp-row">
                    <span class="sp-name" :title="item.original_filename || ''">{{ item.original_filename }}</span>
                    <StatusDot :tone="materialStatus(item).tone" :title="materialTruncationNote(item) ? materialTruncationHint(item) : undefined">{{ materialStatus(item).text }}</StatusDot>
                    <button
                      v-if="item.index_status === 'failed'"
                      type="button"
                      class="link-btn"
                      :disabled="Boolean(busy)"
                      @click="reindexFailed(item)"
                    >重试索引</button>
                  </div>
                  <p class="hint" style="margin:6px 0 0">
                    <template v-if="!qSupplementItems(question.id).length">已为该问题补充素材：点上方「再次检查」，AI 将基于新素材给出确认答案或继续追问。</template>
                    <template v-else-if="qSupplementAllIndexed(question.id)">补充素材已索引完成，点上方「再次检查」，AI 将基于新素材给出确认答案或继续追问。</template>
                    <template v-else-if="qSupplementHasFailed(question.id)">有素材索引失败：点「重试索引」重试，或回到素材准备阶段删除后重新上传。</template>
                    <template v-else>解析与索引自动进行，完成后即可点上方「再次检查」。</template>
                  </p>
                </div>
                <div v-else class="q-actions">
                  <label class="radio">
                    <input
                      v-model="ensureAnswerDraft(question).action"
                      type="radio"
                      :name="question.id"
                      value="adopted"
                    >采纳建议
                  </label>
                  <label class="radio">
                    <input
                      v-model="ensureAnswerDraft(question).action"
                      type="radio"
                      :name="question.id"
                      value="answered"
                    >自定义
                  </label>
                  <label class="radio">
                    <input
                      v-model="ensureAnswerDraft(question).action"
                      type="radio"
                      :name="question.id"
                      value="skipped"
                    >跳过
                  </label>
                  <textarea
                    v-if="ensureAnswerDraft(question).action === 'answered'"
                    v-model="ensureAnswerDraft(question).answer"
                    rows="2"
                    placeholder="输入你的回答"
                  />
                  <button
                    type="button"
                    class="link-btn"
                    :disabled="Boolean(busy)"
                    title="上传新素材回答该问题；上传后本问题关闭，其余问题保留"
                    @click="pickSupplementMaterials(question.id)"
                  >补充素材</button>
                </div>
              </div>
            </div>
            </template>
            <div class="req-save-bar">
              <button type="button" class="ghost" :disabled="Boolean(busy)" @click="onSubmitRequirements">
                {{ busy === "requirements" ? "保存中…" : busy === "followupRound" ? "AI 评估中…" : "保存作答" }}
              </button>
              <!-- 追问反馈就近显示（反馈㉑）：卡片顶部的横幅在长问卷下离保存按钮太远，用户看不见 -->
              <StatusDot v-if="busy === 'followupRound'" tone="running">正在评估你的作答，需要追问的问题会追加在上方…</StatusDot>
              <span v-else-if="followupDone" class="hint" style="margin:0;color:#389e0d">AI 已确认需求充分，可进入编写大纲；补充新素材后仍可点「再次检查」。</span>
              <!-- 反馈㉔：评估被跳过时明示原因与手动出口，别让用户对着"已保存"猜 AI 有没有动 -->
              <span v-else-if="followupSkipNotice" class="hint" style="margin:0;color:#ad6800">{{ followupSkipNotice }}</span>
              <span v-else-if="saveHintText" class="hint" style="margin:0">{{ saveHintText }}</span>
            </div>
          </template>
        </div>
        <!-- 23 号 O3/O4：应答口径卡——AI 对照招标要求与素材逐项建议三态口径，确认后注入大纲/撰写。
             2026-10-24 用户反馈：卡片常驻（未生成问卷时也占位），避免①②④跳号 -->
        <div class="card">
          <h3>③ 应答口径</h3>
          <!-- 2026-11-19 用户反馈：三态口径的含义与选中后果要让用户知道——默认收起，点开看完整说明；
               radio 悬停另有短解（STANCE_HINTS） -->
          <div class="cap-stance-help">
            <button type="button" class="link-btn" @click="capHelpExpanded = !capHelpExpanded">
              {{ capHelpExpanded ? "收起口径说明 ▴" : "三种口径的含义与选中后果 ▾" }}
            </button>
            <div v-if="capHelpExpanded" class="cap-help-rows">
              <div class="cap-help-row">
                <span class="cap-help-tag existing">现有已实现</span>
                <p>含义：我方系统<b>当前已具备</b>该能力。正文将写「本系统已实现…」，并<b>必须引用素材池中的真实依据</b>（项目案例/检测报告/截图）。</p>
                <p class="cap-help-effect">选中的后果：响应最强、最利于得分；但这是事实承诺——<b>没有素材依据硬选＝虚假应标风险</b>（废标/中标后履约纠纷），机检会持续提示「须补素材依据或改判」。</p>
              </div>
              <div class="cap-help-row">
                <span class="cap-help-tag build">本项目建设</span>
                <p>含义：该能力作为<b>本项目的建设内容</b>交付。正文将写「本项目建设内容…」，并给出实施步骤与交付阶段安排。</p>
                <p class="cap-help-effect">选中的后果：保持「全部满足」的正响应、不丢分；但中标后即成为合同义务——需评估实施成本与工期，承诺要能兑现。</p>
              </div>
              <div class="cap-help-row">
                <span class="cap-help-tag confirm">待确认</span>
                <p>含义：素材不足或事实暂不明确，先不写死。正文<b>不写具体能力参数与指标</b>，按「本项目建设内容（具体规则需求确认阶段固化）」兜底。</p>
                <p class="cap-help-effect">选中的后果：交稿安全、绝不虚构；但带风险的条目（★条款/高分项）若拖到开标仍没拍板会失分甚至废标——机检会提示「开标前必须拍板」，请用「复制去确认」线下问清后回来改判。</p>
              </div>
            </div>
          </div>
          <template v-if="!capabilityItems.length">
            <p class="hint">AI 对照招标要求与素材索引，逐条建议应答口径：「现有已实现」（须有素材依据）、「本项目建设」（交付内容）或「待确认」；对把握不足或标注风险的条目会给出确认问题，可复制发给研发/售前线下确认后再拍板。确认保存后口径将注入大纲与章节撰写，杜绝虚构能力。</p>
            <p v-if="!questionnaire.length" class="hint">先完成上方「② 素材检查和需求确认」，AI 检查完成后即可在这里生成口径建议。</p>
            <button type="button" class="primary" :disabled="Boolean(busy) || !analysis || !questionnaire.length" @click="onGenerateCapability">AI 生成口径建议</button>
            <div v-if="busy === 'capability'" class="status-row">
              <StatusDot tone="running">正在对照招标要求与素材逐项判断应答口径…</StatusDot>
              <span class="hint" style="margin:0">处理期间请保持页面打开</span>
            </div>
          </template>
          <template v-else>
            <div class="req-toolbar">
              <button type="button" class="link-btn" :disabled="Boolean(busy)" @click="onGenerateCapability">重新生成建议</button>
              <span class="hint" style="margin:0">需拍板的条目排在上方（待确认/低置信/有风险），逐条改判后点「保存口径」；低风险条目按 AI 建议直接生效。「现有已实现」须有素材依据，否则机检会提示。</span>
            </div>
            <!-- 口径确认项（2026-11-19）：需拍板区平铺决策包（置信度/确认问题/补证指引/风险），
                 风险与低置信排最前；低风险区默认折叠只留计数，想核对再展开 -->
            <template v-if="capDecisionRows.length">
              <h4>需拍板（{{ capDecisionRows.length }} 条）</h4>
              <div v-for="(item, index) in capDecisionRows" :key="`cap-d-${index}`" class="cap-item">
                <div class="cap-head">
                  <strong>{{ item.title }}</strong>
                  <span class="cap-badge" :class="`conf-${item.confidence || 'medium'}`">{{ CONFIDENCE_LABELS[item.confidence || "medium"] }}</span>
                  <span v-if="item.risk_note" class="cap-badge risk">有风险</span>
                </div>
                <p v-if="item.requirement" class="cap-req">{{ item.requirement }}</p>
                <div class="q-actions cap-actions">
                  <label v-for="(label, stanceValue) in STANCE_LABELS" :key="stanceValue" class="radio" :title="STANCE_HINTS[stanceValue]">
                    <input v-model="item.stance" type="radio" :name="`cap-d-${index}`" :value="stanceValue">{{ label }}
                  </label>
                </div>
                <p v-if="item.evidence" class="cap-evidence">素材依据：{{ item.evidence }}</p>
                <p v-else-if="item.stance === 'existing'" class="cap-evidence warn">该口径为「现有已实现」但没有素材依据——建议补充素材或改判，保存后机检会持续提示</p>
                <p v-if="item.confirm_question || item.evidence_needed" class="cap-confirm">
                  <template v-if="item.confirm_question">确认问题：{{ item.confirm_question }}<template v-if="item.confirm_owner">（建议找{{ item.confirm_owner }}确认）</template></template>
                  <template v-if="item.evidence_needed"><br>补齐证据可改判「现有已实现」：{{ item.evidence_needed }}</template>
                  <button type="button" class="link-btn" style="margin-left:6px" @click="copyCapabilityQuestion(item)">复制去确认</button>
                </p>
                <p v-if="item.risk_note" class="cap-risk">风险：{{ item.risk_note }}</p>
                <p v-if="item.note" class="hint" style="margin:2px 0 0">{{ item.note }}</p>
              </div>
            </template>
            <template v-if="capLowRiskRows.length">
              <h4 class="cap-zone-head">
                低风险·按建议确认（{{ capLowRiskRows.length }} 条）
                <button type="button" class="link-btn" @click="capLowRiskExpanded = !capLowRiskExpanded">{{ capLowRiskExpanded ? "收起 ▴" : "展开核对 ▾" }}</button>
              </h4>
              <p class="hint" style="margin:0 0 6px">这些建议置信度高且依据齐全——点「保存口径」即按建议生效；展开可逐条核对或改判。</p>
              <template v-if="capLowRiskExpanded">
                <div v-for="(item, index) in capLowRiskRows" :key="`cap-l-${index}`" class="cap-item cap-item-dim">
                  <div class="cap-head">
                    <strong>{{ item.title }}</strong>
                    <span class="cap-badge" :class="`conf-${item.confidence || 'medium'}`">{{ CONFIDENCE_LABELS[item.confidence || "medium"] }}</span>
                  </div>
                  <p v-if="item.requirement" class="cap-req">{{ item.requirement }}</p>
                  <div class="q-actions cap-actions">
                    <label v-for="(label, stanceValue) in STANCE_LABELS" :key="stanceValue" class="radio" :title="STANCE_HINTS[stanceValue]">
                      <input v-model="item.stance" type="radio" :name="`cap-l-${index}`" :value="stanceValue">{{ label }}
                    </label>
                  </div>
                  <p v-if="item.evidence" class="cap-evidence">素材依据：{{ item.evidence }}</p>
                  <p v-if="item.note" class="hint" style="margin:2px 0 0">{{ item.note }}</p>
                </div>
              </template>
            </template>
            <h4>口径卡（全稿统一措辞）</h4>
            <div class="gen-row">
              <span class="gen-label">统一称谓</span>
              <div class="gen-field gen-inline">
                <label v-for="option in ['我司', '我公司', '我方', '本公司']" :key="option" class="radio">
                  <input v-model="styleCardDraft.self_reference" type="radio" name="cap-self" :value="option" :disabled="Boolean(busy)">{{ option }}
                </label>
              </div>
            </div>
            <div class="gen-row">
              <span class="gen-label">公司名</span>
              <div class="gen-field gen-inline">
                <input v-model="styleCardDraft.company_name" type="text" class="cap-input" placeholder="全稿统一公司名（可留空）" :disabled="Boolean(busy)">
              </div>
            </div>
            <div class="gen-row">
              <span class="gen-label">项目简称</span>
              <div class="gen-field gen-inline">
                <input v-model="styleCardDraft.project_short_name" type="text" class="cap-input" placeholder="全稿统一项目名（可留空）" :disabled="Boolean(busy)">
              </div>
            </div>
            <div class="gen-row">
              <span class="gen-label">禁用词</span>
              <div class="gen-field gen-inline">
                <input v-model="forbiddenWordsText" type="text" class="cap-input" placeholder="逗号/顿号分隔，如：现有支持、行业领先（可留空）" :disabled="Boolean(busy)">
              </div>
            </div>
            <div class="req-save-bar">
              <button type="button" class="ghost" :disabled="Boolean(busy)" @click="onSaveCapability">
                {{ busy === "capabilitySave" ? "保存中…" : "保存口径" }}
              </button>
              <span v-if="capabilitySaved" class="hint" style="margin:0;color:#389e0d">口径已保存并注入大纲/撰写；修改口径后已生成的大纲会标记为基于旧需求。</span>
            </div>
          </template>
        </div>
        <!-- 追问侧栏（决策 32a / 43）：聊天式——历史按时间正序从上往下，输入框固定在卡片底部 -->
        <div class="card qa-card">
          <h3>④ 额外的需求</h3>
          <p class="hint" style="margin:0 0 8px">每条问答点「采纳并入需求」即时生效，无需统一保存。如果您有额外的需求，请告诉 AI；AI 将基于招标要素与已索引素材回答，采纳的问答会并入编写需求（{{ supplementalCount }} 条补充说明），供大纲与撰写参考。每次提问按问答微任务计费。</p>
          <div ref="qaThreadEl" class="qa-thread">
            <p v-if="!qaHistory.length && busy !== 'qaAsk'" class="hint qa-empty">还没有提问。在下方输入框告诉 AI 您的额外需求，问答会按时间顺序显示在这里。</p>
            <div v-for="(item, index) in qaHistory" :key="`${index}-${item.created_at || ''}`" class="qa-item">
              <p class="qa-q">问：{{ item.question }}</p>
              <div class="qa-a md-render" v-html="renderMarkdown(item.answer)"></div>
              <div class="qa-item-foot">
                <span v-if="item.created_at" class="qa-time">{{ formatQaTime(item.created_at) }}</span>
                <button v-if="!item.adopted" type="button" class="link-btn" :disabled="Boolean(busy)" @click="onAdoptQaAnswer(item)">采纳并入需求</button>
                <Tag v-else color="green">已并入</Tag>
              </div>
            </div>
            <div v-if="busy === 'qaAsk'" class="status-row qa-pending">
              <StatusDot tone="running">正在结合素材作答…</StatusDot>
            </div>
          </div>
          <p v-if="qaActionError" class="wiz-error" style="margin:0 0 8px" role="alert">{{ qaActionError }}</p>
          <div class="qa-input-row">
            <input
              v-model="qaQuestion"
              type="text"
              maxlength="2000"
              placeholder="例如：我们的业绩案例该怎么在标书里突出？"
              :disabled="Boolean(busy) || !tenderReady"
              @keydown.enter="onAskQuestion"
            >
            <button type="button" class="primary" :disabled="Boolean(busy) || !tenderReady || !qaQuestion.trim()" @click="onAskQuestion">提交</button>
          </div>
        </div>

        <div v-if="questionnaire.length" class="stage-actions">
          <button type="button" class="ghost" :disabled="Boolean(busy)" @click="gotoStage(0)">上一步</button>
          <div class="action-group">
            <button
              type="button"
              class="primary"
              :disabled="Boolean(busy)"
              @click="onEnterOutline"
            >{{ busy === "requirements" && saveWillChangeAnswers ? "保存并进入下一步…" : "下一步：编写大纲" }}</button>
          </div>
        </div>
        <div v-else class="stage-actions">
          <button type="button" class="ghost" :disabled="Boolean(busy)" @click="gotoStage(0)">上一步</button>
        </div>
      </section>

      <!-- ==================================================== 阶段 3：编写大纲 -->
      <section v-else-if="stageIndex === 2" class="stage-panel">
        <div v-if="wizard.spec_stale" class="stale-tip">
          需求/素材已变化，当前大纲基于旧输入。
          <button type="button" class="link-btn" :disabled="Boolean(busy)" @click="onGenerateSpec">重新生成大纲</button>
          <!-- 目录层数（2026-11-19）：过期重生成前也可就地改层级 -->
          <div class="gen-row" style="margin:6px 0 0">
            <span class="gen-label">目录层数</span>
            <div class="gen-field gen-inline">
              <button
                v-for="depth in GENERATION_OUTLINE_DEPTH_CHOICES"
                :key="depth"
                type="button"
                class="chip"
                :class="{ active: genOptions.outline_depth === depth }"
                :disabled="Boolean(busy)"
                @click="genOptions.outline_depth = depth"
              >{{ depth }} 级</button>
              <span class="hint" style="margin:0 0 0 8px">重新生成时生效</span>
            </div>
          </div>
        </div>
        <!-- 23 号 O7：历史模板素材的目录结构将作为层级/覆盖面参照注入大纲生成 -->
        <p v-if="historyTemplateCount" class="hint" style="margin:0;color:#389e0d">
          已识别 {{ historyTemplateCount }} 份「历史模板」素材——生成大纲时将参照其目录结构（仅作层级与覆盖面参照，不照抄章节名）。
        </p>
        <div class="card">
          <template v-if="!specNodes.length">
            <p class="hint">AI 将根据编写需求、招标要素与素材索引生成大纲：目录结构＋每章摘要＋图表规划。</p>
            <!-- 目录层数（2026-11-19 用户反馈：编写大纲处要能选层级）——生成前就地选择，默认 4 级；
                 与步骤二生成要求同一数据源（genOptions），此处改动随生成落库 -->
            <div class="gen-row" style="margin-bottom:10px">
              <span class="gen-label">目录层数</span>
              <div class="gen-field gen-inline">
                <button
                  v-for="depth in GENERATION_OUTLINE_DEPTH_CHOICES"
                  :key="depth"
                  type="button"
                  class="chip"
                  :class="{ active: genOptions.outline_depth === depth }"
                  :disabled="Boolean(busy)"
                  @click="genOptions.outline_depth = depth"
                >{{ depth }} 级</button>
                <span class="hint" style="margin:0 0 0 8px">目录的目标层级，默认 4 级（章-节-条-目）；想改层级时，调整后重新生成大纲</span>
              </div>
            </div>
            <button type="button" class="primary" :disabled="Boolean(busy)" @click="onGenerateSpec">生成编写大纲</button>
            <!-- 2026-11-29 付费墙后移：零余额用户的付费墙就在这个按钮上（解读与问卷已免费试用），
                 点下去后端回 402 并弹「去充值」；这里先常驻一行说明，不让用户点了才知道 -->
            <p v-if="zeroBalance" class="hint" style="margin:8px 0 0">
              当前可用积分为 0：生成编写大纲需要消耗积分（解读与问卷为免费试用）。
              <button type="button" class="link-btn" @click="openRecharge">去充值</button>
            </p>
            <div v-if="busy === 'spec'" class="status-row">
              <StatusDot tone="running">正在检索素材并编排章节结构…</StatusDot>
              <span class="hint" style="margin:0">处理期间请保持页面打开</span>
            </div>
            <div v-if="busy === 'spec'" class="spec-skeleton" aria-hidden="true">
              <div v-for="n in 5" :key="n" class="sk-line" :style="{ width: `${52 + ((n * 17) % 44)}%`, marginLeft: `${(n % 3) * 22}px` }"></div>
            </div>
            <div v-else-if="indexingMaterials.length" class="status-row">
              <StatusDot tone="waiting">{{ indexingSummary(indexingMaterials) }}；生成的大纲暂不包含这些素材，建议索引完成后再生成</StatusDot>
            </div>
            <p v-if="specActionError && specErrorAt === 'toolbar'" class="spec-inline-error" role="alert">{{ specActionError }}</p>
          </template>
          <template v-else>
            <div class="spec-toolbar">
              <div class="spec-actions">
                <button type="button" class="ghost" :disabled="Boolean(busy) || !specDirty" @click="onSaveSpec">保存修改</button>
                <button type="button" class="ghost" :disabled="Boolean(busy) || !wizard.spec_previous" @click="onRollbackSpec">回退 AI 修订</button>
                <button type="button" class="ghost" @click="setAllCollapsed(false)">全部展开</button>
                <button type="button" class="ghost" @click="setAllCollapsed(true)">全部收起</button>
                <span v-if="specDirty" class="dirty-tip">有未保存的修改</span>
              </div>
              <span
                class="spec-stat"
                :class="{ 'at-limit': specAtLimit || specWordOffTarget !== null }"
                :title="specAtLimit ? specLimitHint : '「预计成稿」= 正文小节的规划篇幅 + 各父章节的章首导语（父章节只写导语）；字数目标来自需求确认阶段的生成要求，偏离时提示但不强制'"
              >
                <template v-if="specWordTarget">目标 {{ formatWordCount(specWordTarget) }}<template v-if="specScopeLabel">（{{ specScopeLabel }}）</template> · </template>{{ specNodes.length }}/{{ OUTLINE_MAX_NODES }} 章 · 预计成稿约 {{ formatWordCount(specTotalWords) }}
              </span>
            </div>
            <p v-if="specActionError && specErrorAt === 'toolbar'" class="spec-inline-error" role="alert">{{ specActionError }}</p>
            <div v-if="specNotice" class="spec-notice" role="status">
              <!-- 系统取舍、AI 合并与字数对账是不同的事（后端用换行分段），分行显示 -->
              <p v-for="(part, index) in specNotice.split('\n')" :key="index">{{ part }}</p>
            </div>
            <p v-else-if="specAtLimit" class="spec-at-limit">大纲已达 {{ OUTLINE_MAX_NODES }} 个章节上限，不能再添加章节；如需新增，请先删除或合并现有章节。</p>
            <p v-else-if="specWordOffTargetHint" class="spec-at-limit">{{ specWordOffTargetHint }}</p>
            <div class="spec-revise">
              <input
                v-model="reviseInstruction"
                type="text"
                placeholder="用一句话让 AI 修改大纲，如：把技术方案拆成三章"
                :disabled="Boolean(busy)"
                @keydown.enter="onReviseSpec"
              >
              <button type="button" class="primary" :disabled="Boolean(busy) || !reviseInstruction.trim()" @click="onReviseSpec">AI 修改</button>
            </div>
            <div v-if="busy === 'specRevise'" class="status-row" style="margin-top:0;margin-bottom:10px">
              <StatusDot tone="running">正在按你的要求修改大纲，完成后可用「回退 AI 修订」对照旧版…</StatusDot>
            </div>
            <p class="hint" style="margin:0 0 8px">同级章节可拖拽排序（目标行上半区=插到它前面，下半区=插到它含子树之后）；点「编辑」展开摘要与图表计划，▾/▸ 折叠子树。</p>
            <div class="spec-tree" role="tree">
              <div
                v-for="row in specRows"
                :key="row.uid"
                class="spec-node"
                :class="{ open: openDetailUid === row.uid }"
              >
                <div
                  class="spec-row"
                  :class="{
                    'drop-before': dragOverIndex === row.index && dragOverPos === 'before',
                    'drop-after': dragOverIndex === row.index && dragOverPos === 'after',
                  }"
                  draggable="true"
                  @dragstart="onSpecDragStart(row.index, $event)"
                  @dragover="onSpecDragOver(row.index, $event)"
                  @dragleave="onSpecDragLeave"
                  @drop="onSpecDrop(row.index, $event)"
                  @dragend="onSpecDragLeave"
                >
                  <span v-for="(guide, gi) in row.guides" :key="gi" class="guide" :class="guide"></span>
                  <button
                    type="button"
                    class="twist"
                    :class="{ leaf: !row.hasChildren }"
                    :disabled="!row.hasChildren"
                    :title="row.hasChildren ? (collapsedUids.has(row.uid) ? '展开子树' : '折叠子树') : ''"
                    @click="toggleCollapse(row.uid)"
                  >{{ collapsedUids.has(row.uid) ? "▸" : "▾" }}</button>
                  <span class="spec-num">{{ row.displayId }}</span>
                  <input
                    v-model="row.node.title"
                    class="spec-title"
                    :maxlength="SPEC_TITLE_MAX_CHARS"
                    @input="markSpecDirty"
                    @focus="openDetailUid = row.uid"
                  >
                  <!-- 含子章节的章节只写章首导语：显示导语篇幅而不是完整预算，否则与成稿对不上 -->
                  <span
                    class="spec-row-meta"
                    :title="specRowIsParent(row.index) ? '含子章节的章节只写一段章首导语（最多 2 段 × 每段 400 字），正文由各子章节撰写' : ''"
                  >{{ specRowIsParent(row.index) ? `导语，约${introPlanWords(row.node)}字` : `约${plannedWords(row.node)}字` }}<template v-if="specChartsEnabled && row.node.charts && row.node.charts.length"> · 图{{ row.node.charts.length }}</template></span>
                  <span class="row-actions">
                    <button type="button" class="link-btn" title="上移（含子树）" @click="moveNode(row.index, -1)">↑</button>
                    <button type="button" class="link-btn" title="下移（含子树）" @click="moveNode(row.index, 1)">↓</button>
                    <button type="button" class="link-btn" :disabled="Boolean(addChildDisabledReason(row.node.level))" :title="addChildDisabledReason(row.node.level)" @click="addNode(subtreeEndOf(row.index), row.node.level + 1)">加子章</button>
                    <button type="button" class="link-btn" :disabled="specAtLimit" :title="specAtLimit ? specLimitHint : ''" @click="addNode(subtreeEndOf(row.index), row.node.level)">加同级</button>
                    <button type="button" class="link-btn danger" @click="removeNode(row.index)">删</button>
                    <button type="button" class="link-btn" @click="toggleDetail(row.uid)">{{ openDetailUid === row.uid ? "收起" : "编辑" }}</button>
                  </span>
                </div>
                <div v-if="openDetailUid === row.uid" class="spec-detail">
                  <textarea
                    v-model="row.node.summary"
                    class="spec-summary"
                    rows="2"
                    :maxlength="SPEC_SUMMARY_MAX_CHARS"
                    placeholder="本章摘要（写作纲领：回应什么、引用哪些素材）"
                    @input="markSpecDirty"
                  />
                  <div class="spec-meta">
                    <label>段落数 <input v-model.number="row.node.article_count" type="number" min="1" max="8" @input="markSpecDirty" @blur="clampSpecCount(row.node, 'article_count', SPEC_ARTICLE_COUNT_MIN, SPEC_ARTICLE_COUNT_MAX)"></label>
                    <label>每段字数 <input v-model.number="row.node.text_count" type="number" min="100" max="3000" step="50" @input="markSpecDirty" @blur="clampSpecCount(row.node, 'text_count', SPEC_TEXT_COUNT_MIN, SPEC_TEXT_COUNT_MAX)"></label>
                  </div>
                  <!-- 配图=否（决策 41）：隐藏图表编辑入口；后端保存时同样强制清空 -->
                  <template v-if="specChartsEnabled">
                    <div v-if="row.node.charts && row.node.charts.length" class="spec-charts">
                      <div v-for="(chart, chartIndex) in row.node.charts" :key="chartIndex" class="chart-row">
                        <select v-model="chart.type" @change="markSpecDirty">
                          <option value="table">表格</option>
                          <option value="pie">占比图</option>
                          <option value="bar">柱状对比图</option>
                          <option value="arch">架构图</option>
                          <option value="flow">流程图</option>
                          <option value="seq">时序图</option>
                          <option value="gantt">横道图</option>
                          <option value="mermaid">图示（存量）</option>
                        </select>
                        <input v-model="chart.title" placeholder="图表标题" @input="markSpecDirty">
                        <input v-model="chart.points" placeholder="要点" @input="markSpecDirty">
                        <button type="button" class="link-btn danger" @click="row.node.charts?.splice(chartIndex, 1); markSpecDirty()">删</button>
                      </div>
                    </div>
                    <button type="button" class="link-btn" :disabled="(row.node.charts?.length || 0) >= SPEC_CHARTS_MAX" :title="(row.node.charts?.length || 0) >= SPEC_CHARTS_MAX ? `每章最多规划 ${SPEC_CHARTS_MAX} 个图表` : ''" @click="addChart(row.node)">＋图表计划</button>
                  </template>
                  <p v-else class="hint" style="margin:4px 0 0">生成要求已选择「不配图」：本章不规划图表，正文全部以文字表达。</p>
                </div>
              </div>
            </div>
          </template>
          <p v-if="specNodes.length && specActionError && specErrorAt === 'actions'" class="spec-inline-error" style="margin:10px 0 0" role="alert">{{ specActionError }}</p>
        </div>
        <div v-if="specNodes.length" class="stage-actions">
          <button type="button" class="ghost" :disabled="Boolean(busy)" @click="gotoStage(1)">上一步</button>
          <button type="button" class="primary" :disabled="Boolean(busy) || !canConfirmSpec" @click="onConfirmSpec">
            {{ wizard.spec_confirmed_at ? "已确认（再次进入撰写）" : "下一步：逐章撰写（确认大纲）" }}
          </button>
        </div>
        <div v-else class="stage-actions">
          <button type="button" class="ghost" :disabled="Boolean(busy)" @click="gotoStage(1)">上一步</button>
        </div>
      </section>

      <!-- ==================================================== 阶段 4：逐章撰写 -->
      <section v-else class="stage-panel">
        <div class="card">
          <template v-if="!task || repicking">
            <h3>{{ repicking ? "继续撰写：选择要撰写的章节" : "选择要撰写的章节" }}</h3>
            <!-- 决策 44：真树 + 三态级联勾选；默认全选已显式物化，「清空」后不回填 -->
            <div class="pick-toolbar">
              <button type="button" class="link-btn" :disabled="Boolean(busy)" @click="selectAllPicks">全选</button>
              <button type="button" class="link-btn" :disabled="Boolean(busy)" @click="clearPicks">清空</button>
              <span class="hint" style="margin:0">已选 {{ selectedNodes.size }} / {{ (wizard.spec || []).length }} 章；勾选父章节会连带其全部子章节，半选表示只选了部分子章节。</span>
              <button v-if="repicking" type="button" class="link-btn" style="margin-left:auto" :disabled="Boolean(busy)" @click="repicking = false">返回</button>
            </div>
            <div class="pick-tree" role="tree">
              <div v-for="row in pickRows" :key="row.id" class="pick-row" role="treeitem">
                <span v-for="(guide, gi) in row.guides" :key="gi" class="guide" :class="guide"></span>
                <button
                  type="button"
                  class="twist"
                  :class="{ leaf: !row.hasChildren }"
                  :disabled="!row.hasChildren"
                  :title="row.hasChildren ? (pickCollapsed.has(row.id) ? '展开子树' : '折叠子树') : ''"
                  @click="togglePickCollapse(row.id)"
                >{{ pickCollapsed.has(row.id) ? "▸" : "▾" }}</button>
                <label class="radio pick-label">
                  <input
                    type="checkbox"
                    :checked="pickState(row.id) === 'checked'"
                    :indeterminate="pickState(row.id) === 'indeterminate'"
                    :disabled="Boolean(busy)"
                    @change="togglePick(row.id)"
                  >
                  <span class="spec-num">{{ row.id }}</span>
                  <span class="pick-title" :title="row.title">{{ displayTitle(row.id, row.title) }}</span>
                </label>
              </div>
            </div>
            <!-- 2026-10-24 用户反馈：固定「审读后统一写入」，不再让用户选写入模式 -->
            <p v-if="repicking" class="hint" style="margin:0 0 10px">{{ repickHint }}</p>
            <p class="hint" style="margin:0 0 10px">流程固定为「审读后统一写入」：全文云端生成 → 推荐先「AI 审读优化全稿」→ 再统一写入 Word。</p>
            <button type="button" class="primary" :disabled="Boolean(busy)" @click="onStartWriting">开始撰写</button>
            <p class="hint">点「开始撰写」会在 Word 当前光标处建立插入锚点——请先在 Word 中点击要开始插入的位置。</p>
          </template>
          <template v-else>
            <div class="writing-head">
              <StatusDot :tone="taskTone">{{ taskStatusText }}</StatusDot>
              <!-- 审读任务上下文不显示「已写入 X / N 章」（分母是本轮修订章数，曾把全稿 60 章
                   误读成 20 章）——改显全稿口径，修订/写入进度在下方区块分别说明 -->
              <span v-if="isReviewTask">
                全稿 {{ reviewChaptersTotal || sections.length }} 章<template v-if="reviewTotalWords"> · {{ reviewTotalWords.toLocaleString() }} 字</template> · 已修订 {{ reviewRevisedSoFar }} 章
              </span>
              <span v-else>已写入 {{ writtenCount }} / {{ sections.length }} 章<template v-if="writtenWords"> · {{ writtenWords.toLocaleString() }} 字</template></span>
              <span v-if="taskRunning" class="hint" style="margin:0">{{ writeMode === "review" ? "全文生成中，完成后统一写入 Word；可离开此页，重新进入会自动恢复进度" : "撰写与写入在后台进行，可离开此页；重新进入会自动恢复进度" }}</span>
              <button v-if="taskRunning" type="button" class="ghost" :disabled="Boolean(busy)" @click="onCancelTask">取消撰写</button>
              <!-- 2026-12-08 生产工单：任务取消/失败后没有任何入口再发起撰写——已结束的任务可「继续撰写」回到章节勾选
                   （默认只勾未生成的章节，新建一个撰写任务）；还没拿到任何生成结果时它是唯一的主操作，给主按钮 -->
              <button
                v-if="canContinueWriting"
                type="button"
                :class="(generatedCount || writtenCount) ? 'ghost' : 'primary'"
                :disabled="Boolean(busy)"
                title="回到章节勾选，默认只勾选尚未生成的章节（已生成的不重复撰写）；将新建一个撰写任务，按实际用量计费"
                @click="onContinueWriting"
              >{{ continueWritingText }}</button>
            </div>
            <p v-if="canContinueWriting && continueWritingHint" class="hint continue-hint" style="margin:0 0 6px">{{ continueWritingHint }}</p>
            <!-- 审读后统一写入（2026-10-24 默认）：完成后先引导 AI 审读，再统一写入；
                 一轮封顶后（isReviewTask）改提示直接写入修订版。
                 「全文已生成」只在任务确实完成、且没有生成失败的章节时说——取消 / 失败 / 有章节没生成时
                 由上方「继续撰写」的说明接手（2026-12-08） -->
            <p
              v-if="!taskRunning && task.status === 'completed' && !failedSectionCount && writeMode === 'review' && generatedCount > 0 && writtenCount === 0 && !isReviewTask"
              class="hint"
              style="margin:0 0 6px"
            >全文已生成。推荐先「AI 审读优化全稿」找出问题并自动修订重点章节，再点「写入 Word」统一输出；着急成稿也可直接写入。</p>
            <!-- 2026-11-19 生产工单：明确告知「审读优化不会减少章节」，防把本轮修订章数误读成全稿章数；
                 审读运行中也展示（全目录 + 审读中/修订中标识，2026-11-19 用户反馈） -->
            <p
              v-if="isReviewTask"
              class="hint"
              style="margin:0 0 6px"
            >AI 审读优化不会删减章节——全稿 {{ reviewChaptersTotal || sections.length }} 章内容完整保留，下方为全稿章节目录；「写入 Word / 重新写入 Word」始终输出全稿全部章节。</p>
            <!-- 2026-10-25 按键优化：主流程动作（审读/写入）升为主按钮并按推荐顺序排列；
                 复制全稿文本（原名「复制全稿 Markdown」）带用途说明；移除类破坏性操作右置隔开 -->
            <div v-if="!taskRunning && (generatedCount > 0 || writtenCount > 0)" class="writing-tools">
              <div class="flow-actions">
                <button
                  v-if="canStartReview && writtenCount === 0"
                  type="button"
                  class="primary"
                  :disabled="Boolean(busy)"
                  title="AI 通读全稿找出影响得分的问题并自动修订重点章节（消耗积分，提交前先出预估确认）"
                  @click="onStartReview"
                >{{ busy === "review" ? "AI 审读优化中…" : "AI 审读优化全稿（推荐先做）" }}</button>
                <button
                  v-if="generatedCount > 0"
                  type="button"
                  :class="(canStartReview && writtenCount === 0) || pendingWriteAllRewritten ? 'ghost' : 'primary'"
                  :disabled="Boolean(busy)"
                  :title="pendingWriteAllRewritten
                    ? '这些章节在 Word 里已有旧版：批量写入会在当前光标处再插入一份，更新文档请在下方目录逐章点「替换 Word 中本章」'
                    : '把已生成的全部章节统一写入当前 Word 文档（不调用 AI、不计费）'"
                  @click="onRewriteAllSections"
                >{{ writtenCount > 0 ? "重新写入 Word" : "写入 Word" }}（{{ generatedCount }} 章待写入）</button>
              </div>
              <button
                type="button"
                class="link-btn"
                :disabled="copyDraftBusy"
                title="复制全部已生成章节的 Markdown 源文本（含表格与图示源码），可粘贴到任意编辑器继续加工"
                @click="copyFullDraft"
              >{{ copyDraftBusy ? "聚合中…" : "复制全稿文本" }}</button>
              <!-- 23 号 O5：撰写完成后可发起一轮 AI 审读（找问题+自动修订重点章，计费预估确认）；
                   已写入后审读降为次要入口（主按钮只在未写入时占据推荐位） -->
              <button
                v-if="canStartReview && writtenCount > 0"
                type="button"
                class="link-btn"
                :disabled="Boolean(busy)"
                title="AI 通读全稿找出影响得分的问题并自动修订重点章节（消耗积分，提交前先出预估确认）"
                @click="onStartReview"
              >{{ busy === "review" ? "AI 审读优化中…" : "AI 审读优化全稿" }}</button>
              <button
                v-if="writtenCount > 0"
                type="button"
                class="link-btn danger remove-all-btn"
                :disabled="Boolean(busy)"
                title="从当前 Word 文档删除全部 AI 撰写章节及你在其中的手工修改（一次 Ctrl+Z 可整体恢复）；移除后可在目标位置重新写入"
                @click="onRemoveAllSections"
              >移除全部 AI 内容</button>
            </div>
            <!-- 23 号 O5：审读报告（Reader 问题清单 + 自动修订统计；修订章用「替换 Word 中本章」更新）
                 + 2026-11-19：severity 优先选章说明 + 待修订章「继续修订」入口（用户决定，逐段预估确认）
                 + 2026-11-19（二轮反馈）：明细默认收起只留概要（严重程度分布 + 修订统计），愿意看再展开 -->
            <div v-if="!taskRunning && isReviewTask && reviewFindings.length" class="card qc-card">
              <h3>审读报告</h3>
              <p class="hint" style="margin:0 0 8px">
                AI 通读全稿 {{ reviewChaptersTotal || sections.length }} 章，发现 {{ reviewFindings.length }} 个问题
                （严重 {{ reviewSeverityCounts.high }} · 中等 {{ reviewSeverityCounts.medium }} · 轻微 {{ reviewSeverityCounts.low }}）；
                本轮已自动修订 {{ reviewRevisedCount }} 章（按严重程度优先选章，单轮上限 20 章）。
                <template v-if="reviewPending.length">仍有 {{ reviewPending.length }} 章待修订（含 {{ reviewPendingHighCount }} 章严重问题）。</template>
                <template v-else>待修订章节已全部处理。</template>
              </p>
              <div v-if="reviewPending.length" style="margin:0 0 10px">
                <button
                  type="button"
                  class="ghost"
                  :disabled="Boolean(busy)"
                  title="按上轮审读结论继续修订剩余问题章节（不通读全稿，费用低于完整审读；提交前先出预估确认）"
                  @click="onStartReviewContinue"
                >{{ busy === "review" ? "AI 修订中…" : `继续修订剩余 ${reviewPending.length} 章（预估后确认）` }}</button>
                <p class="hint" style="margin:6px 0 0">
                  待修订章节：
                  <template v-for="(item, index) in reviewPending" :key="item.node_id"
                    >{{ index ? "、" : "" }}{{ item.node_id }}{{ item.top_severity === "high" ? "（严重）" : "" }}</template>
                </p>
              </div>
              <button
                type="button"
                class="link-btn"
                @click="reviewFindingsExpanded = !reviewFindingsExpanded"
              >{{ reviewFindingsExpanded ? "收起问题明细 ▴" : `展开全部 ${reviewFindings.length} 条问题明细 ▾` }}</button>
              <template v-if="reviewFindingsExpanded">
                <ul class="qc-list findings-list">
                  <li
                    v-for="(item, index) in reviewFindings"
                    :key="index"
                    :class="{ error: item.severity === 'high', warn: item.severity === 'medium' }"
                  >
                    <span class="qc-badge" :class="`rev-${item.severity}`">{{ REVIEW_SEVERITY_TEXT[item.severity] }}</span>
                    <span v-if="item.node_id" class="qc-node">{{ item.node_id }}</span>
                    <template v-if="item.where">{{ item.where }}：</template>{{ item.issue }}
                  </li>
                </ul>
                <p class="hint">严重/中等问题对应的章节已自动修订（目录中标「已修订」）；轻微问题未改动、仅供人工参考。注意：AI 修订只更新系统里的稿子，<b>Word 文档仍是旧版</b>，需手动更新——逐章更新：在下方目录对「已修订」的章节点「替换 Word 中本章」（原位替换旧章，只动该章，其余内容不变）；整本更新：先「移除全部 AI 内容」（一次 Ctrl+Z 可整体恢复）再「重新写入 Word」。</p>
              </template>
            </div>
            <!-- 23 号 O1/O6 + 2026-10-25 质检自动修复闭环：error 项由系统自动修复并复检后才呈现，
                 用户不再面对「需处理」清单；残留（多轮未消除，罕见）才出现且直接给重生成指引 -->
            <div v-if="!taskRunning && (docChecks.length || autoFixInfo)" class="card qc-card">
              <h3>全稿质检报告</h3>
              <p class="hint" style="margin:0 0 8px">
                <template v-if="autoFixInfo && autoFixInfo.fixedTotal">系统已自动修复 {{ autoFixInfo.fixedTotal }} 处不合格项（经 {{ autoFixInfo.rounds }} 轮修复复检）。</template>
                <template v-if="autoFixInfo && autoFixInfo.renumberedCaptions">已重排图表编号 {{ autoFixInfo.renumberedCaptions }} 处（消除跨章重号）。</template>
                <template v-if="autoFixInfo && autoFixInfo.compressedNodes">已压缩超稿章节 {{ autoFixInfo.compressedNodes }} 章向规划篇幅收敛。</template>
                <template v-if="lengthInfo && lengthInfo.continuedNodes">{{ lengthInfo.continuedNodes }} 个正文小节初稿篇幅不足，撰写时已自动续写。</template>
                <template v-if="docCheckErrors.length">仍有 {{ docCheckErrors.length }} 处经自动修复未完全消除——建议对相应章节单章重生成。</template>
                <template v-else>全稿机检通过。</template>
                <template v-if="docCheckWarnings.length">另有 {{ docCheckWarnings.length }} 条提示供人工确认。</template>
              </p>
              <ul v-if="docChecks.length" class="qc-list">
                <li v-for="(item, index) in docChecks" :key="index" :class="item.severity">
                  <span class="qc-badge">{{ item.severity === "error" ? "建议重生成" : "提示" }}</span>
                  <span v-if="item.node_id" class="qc-node">{{ item.node_id }}</span>
                  {{ item.detail }}
                </li>
              </ul>
            </div>
            <!-- 23 号批次五 E1：图表统计（bidfig 模式正文不应再出现 mermaid；降级=数据无效已省略） -->
            <div v-if="!taskRunning && figStats && (figStats.bidfig || figStats.mermaid || figStats.degraded)" class="card qc-card">
              <h3>图表统计</h3>
              <p class="hint" style="margin:0">
                引擎：{{ figStats.fig_mode === "bidfig" ? "新版渲染（bidfig）" : "标准（mermaid）" }}；
                bidfig {{ figStats.bidfig }} 块 · mermaid {{ figStats.mermaid }} 块 · 数据无效已省略 {{ figStats.degraded }} 块。
                <template v-if="figStats.fig_mode === 'bidfig' && figStats.mermaid">
                  当前为新版渲染，正文不应出现 mermaid 图——建议对相关章节单章重生成。</template>
              </p>
            </div>
            <!-- 23 号 O2：得分点覆盖矩阵（无评分台账时 summary 不含该字段，卡片自动隐藏） -->
            <div v-if="!taskRunning && scoreCoverage.length" class="card qc-card">
              <h3>得分点覆盖</h3>
              <p class="hint" style="margin:0 0 8px">
                {{ scoreCoverage.length }} 个评分项已映射<template v-if="businessScoreItems.length">（含商务/报价类 {{ businessScoreItems.length }} 项，商务人工准备、不计入覆盖）</template><template v-if="bidderFactScoreItems.length">（{{ bidderFactScoreItems.length }} 项靠持证人数/行驶证/过往经验等投标人既有材料得分，技术章只在正文写「（请补充）」指向商务附件，不计入覆盖）</template>；<template v-if="uncoveredScoreItems.length">技术类尚有 {{ uncoveredScoreItems.length }} 项未覆盖——超出技术标生成范围或需在大纲补章（商务标请线下编制）。</template><template v-else>技术类评分项均有章节响应。</template>
              </p>
              <ul class="qc-list coverage-list">
                <li
                  v-for="(item, index) in scoreCoverage"
                  :key="index"
                  :class="{ error: !item.is_business && !item.needs_bidder_facts && !item.covered_by.length, facts: item.needs_bidder_facts }"
                >
                  <span class="qc-badge">{{ coverageBadgeText(item) }}</span>
                  <span class="score-title">{{ item.title }}</span>
                  <span v-if="item.weight" class="score-weight">{{ item.weight }}</span>
                  <span v-if="item.covered_by.length" class="qc-node">{{ item.covered_by.join("、") }}</span>
                </li>
              </ul>
            </div>
            <div v-if="writeError" class="wiz-error">
              {{ writeError }}
              <button v-if="anchorLost" type="button" class="link-btn" :disabled="Boolean(busy)" @click="repositionAnchor">重新定位插入点</button>
            </div>
            <div ref="logScrollRef" class="event-log">
              <div v-for="log in eventLog" :key="`${log.time}-${log.text}`" class="log-line" :class="log.kind">
                <span class="log-time">{{ log.time }}</span>{{ log.text }}
              </div>
            </div>
            <!-- 2026-11-19 用户反馈：审读运行中也展示全稿目录，正在审读的批/正在修订的章带状态标识 -->
            <p v-if="isReviewTask" class="hint" style="margin:0 0 6px">
              <template v-if="taskRunning">正在逐章审读全稿 {{ reviewChaptersTotal || sections.length }} 章目录——标「审读中」的是当前正在通读的章节，进入修订后标「修订中」；其余章节为已生成内容、暂未处理。</template>
              <template v-else>全稿 {{ reviewChaptersTotal || sections.length }} 章目录如下；本轮自动修订了 {{ reviewRevisedSoFar }} 章（标「已修订」，已更新为修订版），其余章节为原生成内容、未改动。</template>
            </p>
            <ul class="section-list">
              <li v-for="section in sortedSections" :key="section.node_id" class="section-row">
                <span class="doc-name">{{ section.node_id }} {{ displayTitle(section.node_id, section.title) }}</span>
                <StatusDot v-if="writingNode === section.node_id" tone="running">写入 Word 中…</StatusDot>
                <!-- 2026-11-19 用户反馈：审读轮全目录展示——正在审读的批/正在修订的章给运行态标识 -->
                <StatusDot v-else-if="reviewingNodes.has(section.node_id)" tone="running">审读中…</StatusDot>
                <StatusDot v-else :tone="sectionTone(section.status)">{{ sectionStatusText(section) }}</StatusDot>
                <button
                  v-if="section.status === 'generated' && !writingNode"
                  type="button"
                  class="link-btn"
                  data-testid="section-write"
                  @click="onWriteSectionFromRow(section.node_id)"
                >写入 Word</button>
                <button type="button" class="link-btn" @click="previewSection(section.node_id)">预览</button>
                <!-- 任务结束后即可重生成（后端只要求任务终态 + 章节在当前大纲内）：失败、取消时没轮到的章节同样放行——
                     此前只给有生成结果的章，失败的章没有任何动作（2026-12-08 生产工单） -->
                <button v-if="!taskRunning" type="button" class="link-btn" @click="onRegenerateSection(section.node_id)">{{ regenerateLabel(section) }}</button>
                <!-- 「替换 Word 中本章」：本章写入过 Word（writtenInWord，节点级）或全稿已有写入章时给——
                     重写某章后该行不再是 written，只看 writtenCount 会把按钮藏起来、用户只能再插一份 -->
                <button
                  v-if="!taskRunning && section.status === 'generated' && (writtenCount > 0 || writtenInWord.has(section.node_id) || isReviewTask)"
                  type="button"
                  class="link-btn"
                  @click="replaceSectionInWord(section.node_id)"
                >替换 Word 中本章</button>
              </li>
            </ul>
            <p class="hint">每章写入后可用一次 Ctrl+Z 撤销该章；重生成完成后用「替换 Word 中本章」更新旧章（会覆盖本章内的人工修改）。</p>
          </template>
        </div>
      </section>
    </template>

    <a-modal
      v-model:open="materialIndexModal.open"
      :title="materialIndexModal.title"
      :footer="null"
      width="640px"
    >
      <div class="index-md md-render" v-html="renderMarkdown(materialIndexModal.content)"></div>
    </a-modal>

    <a-modal
      v-model:open="previewModal.open"
      :title="previewModal.title"
      :footer="null"
      width="720px"
    >
      <div class="preview-body">
        <template v-for="(segment, index) in previewSegments" :key="index">
          <pre v-if="segment.kind === 'text'" class="preview-text">{{ segment.content }}</pre>
          <img
            v-else-if="segment.kind === 'svg'"
            :src="svgToDataUrl(segment.content)"
            alt="图表预览"
            style="max-width: 100%; height: auto"
          >
          <blockquote v-else class="preview-mermaid">
            <pre>{{ segment.content }}</pre>
          </blockquote>
        </template>
      </div>
    </a-modal>

    <!-- 写入 Word 前的样式提示：始终提示（不判断样式是不是默认值）；文案与按钮顺序照三方约定，
         data-testid 供本机验证脚本定位。遮罩不可点关闭，「取消」与右上角关闭都不写入 -->
    <a-modal
      :open="styleGate.open"
      title="写入前先设置文档样式"
      :mask-closable="false"
      width="520px"
      @cancel="onStyleGateCancel"
    >
      <div class="style-gate" data-testid="wizard-style-gate">
        <p class="style-gate-intro">{{ STYLE_GATE_INTRO }}</p>
        <p v-if="!canOpenStyleSettings" class="style-gate-intro style-gate-legacy">{{ STYLE_GATE_LEGACY_HINT }}</p>
        <section v-if="canDescribeStyles" class="style-gate-summary" data-testid="style-gate-summary">
          <div class="style-gate-summary-head">
            <span>当前文档样式</span>
            <button
              type="button"
              class="link-btn"
              data-testid="style-gate-refresh"
              :disabled="styleGate.loading || styleGate.applying"
              @click="loadDocumentStyles"
            >重新读取</button>
          </div>
          <p v-if="styleGate.loading" class="style-gate-state">正在读取当前文档的样式…</p>
          <p v-else-if="styleGate.failed" class="style-gate-state is-failed">读取当前文档的样式失败</p>
          <ul v-else-if="styleGateLines.length" class="style-gate-lines">
            <li v-for="line in styleGateLines" :key="line">{{ line }}</li>
          </ul>
        </section>
        <p
          v-if="styleGate.notice"
          class="style-gate-notice"
          :class="styleGate.noticeTone"
          data-testid="style-gate-notice"
        >{{ styleGate.notice }}</p>
      </div>
      <template #footer>
        <div class="style-gate-footer">
          <button
            v-if="canOpenStyleSettings"
            type="button"
            class="ghost"
            data-testid="style-gate-open"
            :disabled="styleGate.opening || styleGate.applying"
            @click="onStyleGateOpenSettings"
          >{{ styleGate.opening ? "正在打开…" : "打开样式设置" }}</button>
          <button
            v-if="canApplyStylePreset"
            type="button"
            class="ghost"
            data-testid="style-gate-preset"
            :disabled="styleGate.applying"
            @click="onStyleGateApplyPreset"
          >{{ styleGate.applying ? "正在套用…" : "套用常用设置" }}</button>
          <button type="button" class="ghost" data-testid="style-gate-cancel" @click="onStyleGateCancel">取消</button>
          <button type="button" class="primary" data-testid="style-gate-start" @click="onStyleGateStart">开始写入</button>
        </div>
      </template>
    </a-modal>
  </div>
</template>

<style scoped>
.wizard-page{--brand:#d7041a;--brand-deep:#b80015;box-sizing:border-box;display:flex;flex-direction:column;width:100%;max-width:760px;min-height:100vh;margin:0 auto;padding:0 12px 36px;background:#f5f5f5;color:#222;overflow-x:hidden;font-family:"Microsoft YaHei","PingFang SC",Arial,sans-serif;font-size:13px}
/* 顶部区域与暗标检查页（BlindCheckView）同款：品牌线 + panel-header（logo/余额）+ hero 卡（标题/说明/文档状态） */
.brand-line{height:3px;margin:0 -12px;background:linear-gradient(90deg,var(--brand),var(--brand-deep))}
.panel-header{display:flex;align-items:center;justify-content:space-between;gap:12px;min-height:60px;padding:10px 4px}
.panel-logo{width:108px;height:auto;object-fit:contain}
.account-strip{display:flex;align-items:center;gap:7px;min-width:0}
.metric-pill{display:inline-flex;align-items:center;box-sizing:border-box;height:29px;min-width:88px;padding:0 11px 0 9px;border-radius:999px;background:linear-gradient(180deg,#fafafa 0%,#fbe3be 9%,#fbe1ba 50%,#fbe3be 91%,#fafafa 100%);white-space:nowrap;color:#333;font-size:11px;font-weight:600}.metric-pill::before{content:"";width:17px;height:20px;flex:0 0 17px;margin-right:5px;background:var(--pill-icon) center/contain no-repeat}
.blind-card{box-sizing:border-box;width:100%;margin-bottom:12px;padding:17px;background:#fff;border:1px solid #e8e8e8;border-radius:12px;box-shadow:0 3px 14px rgba(40,28,30,.045)}
.hero-card{position:relative;overflow:hidden;border-top:3px solid var(--brand)}
.hero-card::after{content:"";position:absolute;right:-34px;top:-52px;width:116px;height:116px;border-radius:50%;background:linear-gradient(135deg,rgba(215,4,26,.12),rgba(215,4,26,0));pointer-events:none}
.hero-head{position:relative;z-index:1;display:flex;align-items:flex-start;justify-content:space-between;gap:8px}
.hero-head-actions{display:flex;flex:0 0 auto;align-items:center;gap:6px}
.hero-action.active{border-color:var(--brand);color:var(--brand)}
.section-kicker{margin-bottom:5px;color:var(--brand);font-size:10px;font-weight:700;letter-spacing:.12em}
.hero-card h1{position:relative;margin:0;color:#171717;font-size:22px;line-height:1.35}
.hero-card>p{position:relative;margin:8px 0 13px;color:#777;font-size:12px;line-height:1.65}
.document-state{display:flex;min-width:0;align-items:center;gap:7px;padding:8px 10px;border-radius:7px;background:#fafafa;color:#999;font-size:11px}
.state-ready{background:#f6ffed;color:#3d9b18}
.state-busy{background:#fffbe6;color:#c58608}
.dot{width:7px;height:7px;flex:0 0 7px;border-radius:50%;background:currentColor}
.document-name{min-width:0;margin-left:auto;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#555}
.reconnect-btn,.hero-action{flex:0 0 auto;padding:3px 9px;border:1px solid #ddd;border-radius:5px;background:#fff;color:#666;font:inherit;font-size:10px;line-height:1.4;cursor:pointer;transition:border-color .2s,color .2s}
.reconnect-btn:hover,.hero-action:hover:not(:disabled){border-color:var(--brand);color:var(--brand)}
.hero-action{padding:4px 11px;font-size:11px}
.hero-action:disabled{opacity:.5;cursor:not-allowed}
.hero-error{position:relative;margin-top:11px;padding:9px 10px;border:1px solid #ffccc7;border-radius:7px;background:#fff1f0;color:#c53030;font-size:11px;line-height:1.55;overflow-wrap:anywhere}
.wiz-loading{padding:60px 16px;text-align:center;color:#888}
.wiz-error{margin:8px 16px;padding:9px 12px;border:1px solid #ffccc7;border-radius:7px;background:#fff1f0;color:#c23b3b;font-size:12px;line-height:1.6}
.guide-card{margin:40px auto;padding:28px;width:min(460px,calc(100vw - 28px));background:#fff;border:1px solid #e8e8e8;border-top:3px solid #d7041a;border-radius:12px;text-align:center}
.guide-card h2{margin:0 0 10px;font-size:17px}
.guide-card p{color:#777;line-height:1.7;margin:0 0 18px}
.new-project-row{display:flex;gap:8px}
.new-project-row input{flex:1;border:1px solid #e5e5e5;border-radius:6px;padding:7px 10px;font-size:13px}
.new-project-row input:focus{outline:none;border-color:#d7041a}
.project-list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:8px}
.project-row{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:10px 12px;border:1px solid #f0f0f0;border-radius:9px}
.project-row.archived{background:#fafafa}
.project-main{display:flex;align-items:center;gap:8px;flex:1;min-width:0;cursor:pointer}
.project-row.archived .project-main{cursor:default}
.project-meta{display:flex;align-items:center;gap:10px;color:#999;font-size:12px}
.project-tender{max-width:130px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.project-actions{display:flex;gap:2px;flex-shrink:0}
.rename-input{flex:1;border:1px solid #e5e5e5;border-radius:6px;padding:5px 8px;font-size:13px}
.rename-input:focus{outline:none;border-color:#d7041a}
.archived-toggle{font-size:13px;margin:2px 0 8px}
.stage-bar{display:flex;gap:6px;margin-bottom:12px;padding:6px 8px;background:#fff;border:1px solid #e8e8e8;border-radius:12px;box-shadow:0 3px 14px rgba(40,28,30,.045);overflow-x:auto}
.stage-item{display:flex;align-items:center;gap:7px;padding:9px 13px;border:0;border-bottom:2px solid transparent;background:transparent;color:#888;cursor:pointer;font-size:13px;white-space:nowrap}
.stage-item.active{color:#d7041a;border-bottom-color:#d7041a;font-weight:600}
.stage-item.done{color:#52c41a}
.stage-item:disabled{opacity:.45;cursor:not-allowed}
.stage-no{display:inline-flex;align-items:center;justify-content:center;width:18px;height:18px;border:1px solid currentColor;border-radius:50%;font-size:11px}
.stage-panel{padding:0 0 24px;display:flex;flex-direction:column;gap:12px}
/* 2026-10-25 步骤指引：当前阶段标题头（步骤一~四徽标+推荐顺序+第 X/4 步） */
.stage-head{display:flex;flex-direction:column;gap:4px;padding:10px 14px;background:#fff;border:1px solid #ebebeb;border-radius:10px}
.stage-head h2{margin:0;font-size:15px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.step-tag{display:inline-flex;align-items:center;padding:1px 10px;border-radius:999px;background:#fdeaea;color:#d7041a;font-size:12px;font-weight:600;white-space:nowrap}
.step-progress{margin-left:auto;color:#bbb;font-size:12px;font-weight:400;white-space:nowrap}
.stage-guide{margin:0;color:#888;font-size:12px;line-height:1.7}
.card{background:#fff;border:1px solid #ebebeb;border-radius:10px;padding:14px}
.card h3{margin:0 0 10px;font-size:14px}
.card h4{margin:14px 0 8px;font-size:13px;color:#555}
.hint{color:#999;font-size:12px;line-height:1.7;margin:8px 0 0}
/* 2026-10-23 商务屏蔽：第一步「仅生成技术标书」醒目提示 */
.tech-only-notice{padding:10px 12px;border:1px solid #bcd3f5;border-left:4px solid #2f6fdd;border-radius:7px;background:#f4f9ff;color:#31465f;font-size:13px;line-height:1.8}
.tech-only-notice strong{color:#1d4fa5}
.doc-line{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.doc-name{font-weight:500;word-break:break-all}
.upload-btn{display:block;padding:18px;border:1.5px dashed #d9d9d9;border-radius:9px;text-align:center;color:#666;cursor:pointer;margin:4px 0}
.upload-btn:hover{border-color:#d7041a;color:#d7041a}
.upload-btn.disabled{opacity:.5;pointer-events:none}
.material-summary{display:flex;gap:14px;color:#777;margin-bottom:8px}
.src-tabs{display:flex;gap:6px;margin-bottom:10px;border-bottom:1px solid #f0f0f0}
.src-tabs button{padding:7px 14px;border:0;border-bottom:2px solid transparent;background:transparent;color:#888;cursor:pointer;font-size:13px}
.src-tabs button.active{color:#d7041a;border-bottom-color:#d7041a;font-weight:600}
.local-cat-row{display:flex;align-items:center;gap:8px;margin-bottom:8px;color:#777;font-size:12px}
.local-cat-row select{border:1px solid #e5e5e5;border-radius:6px;padding:5px 8px;font-size:12px;max-width:180px}
.cat-chips{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px}
.cat-chip{padding:3px 11px;border:1px solid #e8e8e8;border-radius:999px;background:#fff;color:#666;cursor:pointer;font-size:12px}
.cat-chip.active{border-color:#d7041a;color:#d7041a;background:#fff5f4}
.cat-chip:disabled{opacity:.5;cursor:not-allowed}
.client-error{padding:8px 12px;border:1px solid #ffccc7;border-radius:7px;background:#fff1f0;color:#c23b3b;font-size:12px;line-height:1.7}
.client-list{list-style:none;margin:0 0 10px;padding:0;max-height:260px;overflow:auto;display:flex;flex-direction:column;gap:5px}
.client-row{display:flex;align-items:center;gap:8px;padding:6px 8px;border:1px solid #f0f0f0;border-radius:7px}
.client-row.checked{border-color:#d7041a;background:#fff5f4}
.kv-table{width:100%;border-collapse:collapse;margin:4px 0 8px;font-size:12px}
.kv-table th{width:130px;text-align:left;font-weight:600;color:#555;white-space:nowrap;vertical-align:top;padding:6px 10px;background:#fafafa;border:1px solid #eee}
.kv-table td{color:#333;padding:6px 10px;border:1px solid #eee;line-height:1.7;word-break:break-all}
.analysis-group{margin:6px 0 8px;font-size:12px}
.analysis-group>strong{display:block;margin-bottom:2px;color:#555}
.analysis-reqs{margin:4px 0 8px;padding-left:18px;color:#666;font-size:12px;line-height:1.8}
/* 评分台账（23 号 O2）：标题/分值/评审标准同行，分值橙色徽标 */
.score-items>li{display:flex;align-items:baseline;gap:6px;flex-wrap:wrap}
.score-title{color:#444}
.score-weight{flex:none;padding:0 6px;border-radius:8px;background:#fff7e6;color:#d46b08;font-size:11px;font-weight:600}
.score-criteria{color:#999;font-size:11.5px}
/* 全稿质检报告卡 / 得分点覆盖卡（23 号 O1/O2） */
.qc-card{border-top:3px solid #e6f7ff}
.qc-list{margin:0;padding:0;list-style:none;display:flex;flex-direction:column;gap:5px}
/* 审读问题明细展开态限高滚动（2026-11-19 二轮反馈）：几十条明细也不把页面撑穿 */
.findings-list{max-height:340px;overflow-y:auto;margin-top:6px;padding-right:4px}
.qc-list>li{display:flex;align-items:baseline;gap:7px;flex-wrap:wrap;padding:5px 8px;border-radius:6px;background:#fafafa;color:#555;font-size:12px;line-height:1.6}
.qc-list>li.error{background:#fff1f0;color:#a8071a}
.qc-badge{flex:none;padding:0 7px;border-radius:8px;background:#ededed;color:#666;font-size:10.5px;font-weight:600}
.qc-list>li.error .qc-badge{background:#ffccc7;color:#a8071a}
/* 既有事实类得分点（33 号 §5.2）：橙色「需商务附件支撑」——不是错误，但不能算已覆盖 */
.qc-list>li.facts .qc-badge{background:#ffe7ba;color:#ad4e00}
.qc-node{flex:none;padding:0 6px;border-radius:6px;border:1px solid #e8e8e8;color:#888;font-size:10.5px}
/* 审读报告（23 号 O5）：严重红/中等橙/轻微灰徽标，中等行浅橙底 */
.qc-badge.rev-high{background:#ffccc7;color:#a8071a}
.qc-badge.rev-medium{background:#ffe7ba;color:#ad4e00}
.qc-badge.rev-low{background:#ededed;color:#888}
.qc-list>li.warn{background:#fffbe6;color:#7a5200}
/* 应答口径卡（23 号 O3/O4）：条目卡 + 素材依据行 + 口径卡输入 */
.cap-item{padding:9px 10px;border:1px solid #f0f0f0;border-radius:8px;margin-bottom:7px}
.cap-head strong{font-size:12.5px}
.cap-req{margin:3px 0 0;color:#888;font-size:12px;line-height:1.6}
.cap-actions{margin-top:6px;margin-bottom:0}
.cap-evidence{margin:5px 0 0;color:#389e0d;font-size:11.5px}
.cap-evidence.warn{color:#d46b08}
.cap-input{flex:1;min-width:200px;border:1px solid #e5e5e5;border-radius:6px;padding:5px 8px;font-size:12px}
.cap-input:focus{outline:none;border-color:#d7041a}
/* 口径确认项（2026-11-19）：置信度/风险徽章 + 确认问题与风险行 + 低风险折叠区弱化 */
.cap-badge{display:inline-block;margin-left:6px;padding:1px 7px;border-radius:9px;font-size:10.5px;font-weight:600;vertical-align:1px}
.cap-badge.conf-high{background:#f6ffed;color:#389e0d}
.cap-badge.conf-medium{background:#fffbe6;color:#d48806}
.cap-badge.conf-low{background:#fff1f0;color:#cf1322}
.cap-badge.risk{background:#fff1f0;color:#a8071a}
.cap-confirm{margin:5px 0 0;color:#0958d9;font-size:12px;line-height:1.6}
.cap-risk{margin:5px 0 0;color:#a8071a;font-size:12px;line-height:1.6}
.cap-item-dim{background:#fafafa}
.cap-zone-head{margin-top:12px}
/* 三态口径说明展开块（2026-11-19）：含义+选中后果，默认收起只留一行入口 */
.cap-stance-help{margin:2px 0 8px}
.cap-stance-help .link-btn{padding-left:0}
.cap-help-rows{margin-top:6px;display:flex;flex-direction:column;gap:7px}
.cap-help-row{padding:8px 10px;border:1px solid #f0f0f0;border-radius:8px;background:#fafafa}
.cap-help-row p{margin:3px 0 0;font-size:12px;line-height:1.7;color:#555}
.cap-help-row p:first-of-type{margin-top:6px}
.cap-help-effect{color:#873800}
.cap-help-tag{display:inline-block;padding:1px 8px;border-radius:9px;font-size:11px;font-weight:600}
.cap-help-tag.existing{background:#f6ffed;color:#389e0d}
.cap-help-tag.build{background:#e6f4ff;color:#0958d9}
.cap-help-tag.confirm{background:#fffbe6;color:#d46b08}
.analysis-suggest{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin:4px 0 8px;font-size:12px}
.suggest-chip{padding:2px 10px;border:1px solid #ffd6d0;border-radius:999px;background:#fff5f4;color:#b80015;cursor:default}
.material-list{list-style:none;margin:8px 0 0;padding:0;display:flex;flex-direction:column;gap:6px}
.material-row,.section-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:6px 8px;border:1px solid #f0f0f0;border-radius:7px}
.link-btn{border:0;background:transparent;color:#1677ff;cursor:pointer;padding:0 2px;font-size:12px}
.link-btn:disabled{color:#bfbfbf;cursor:not-allowed}
/* 2026-10-25 按键优化：成稿动作行——主流程按钮组 + 次要链接 + 破坏性操作右置隔开 */
.writing-tools{display:flex;flex-wrap:wrap;align-items:center;gap:4px 14px;margin:2px 0 8px}
.flow-actions{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.remove-all-btn{margin-left:auto}
/* 完整操作指引面板（hero 常驻入口展开；类名避开既有 .guide-card=无权限提示卡） */
.full-guide-card{margin-top:10px}
.guide-steps{margin:0 0 10px;padding-left:20px;display:flex;flex-direction:column;gap:6px;font-size:12px;line-height:1.8}
.guide-steps b{color:#333}
.guide-sub{margin:0 0 8px;font-size:12px;line-height:1.8;color:#555}
.guide-sub b{color:#333}
.link-btn.danger{color:#cf1322}
.danger{color:#cf1322}
.stale-tip{padding:8px 12px;border:1px solid #ffe58f;border-radius:7px;background:#fffbe6;color:#8c6d1f;font-size:12px}
.stage-actions{display:flex;justify-content:space-between;gap:10px}
button.primary{padding:9px 22px;border:0;border-radius:7px;background:linear-gradient(90deg,#d7041a,#b80015);color:#fff;cursor:pointer}
button.primary:disabled{opacity:.5;cursor:not-allowed}
button.ghost{padding:8px 16px;border:1px solid #d9d9d9;border-radius:7px;background:#fff;color:#555;cursor:pointer}
button.ghost:disabled{opacity:.5;cursor:not-allowed}
.q-card{border:1px solid #f0f0f0;border-radius:9px;padding:10px 12px;margin-bottom:10px}
.req-toolbar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:8px}
.req-save-bar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:12px;padding-top:10px;border-top:1px dashed #e5e6eb}
.supplement-progress{border:1px solid #d6e6fb;background:#f7faff;border-radius:6px;padding:8px 10px;margin:0 0 10px}
.supplement-progress .sp-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-weight:600;margin-bottom:4px}
.supplement-progress .sp-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:2px 0}
.supplement-progress .sp-name{max-width:360px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.q-supplement{border:1px solid #d6e6fb;background:#f7faff;border-radius:6px;padding:8px 10px;margin-top:8px}
.q-supplement .sp-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:2px 0}
.q-supplement .sp-name{max-width:360px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.round-head{margin:14px 0 6px;padding:4px 10px;background:#f0f7ff;border-left:3px solid #2f6fdd;font-size:13px}
/* 生成要求卡（决策 38-42） */
.gen-row{display:flex;align-items:flex-start;gap:10px;padding:6px 0;border-top:1px dashed #f0f0f0}
.gen-row:first-of-type{border-top:0}
/* 2026-10-23 商务屏蔽：生成内容固定技术应标的静态展示 */
.gen-fixed{padding-top:3px;color:#555;font-size:12.5px;line-height:1.6}
.gen-label{flex:none;width:64px;padding-top:3px;font-size:12.5px;font-weight:600;color:#444}
.gen-field{flex:1;min-width:0;display:flex;flex-direction:column;gap:6px}
.gen-inline{flex-direction:row;flex-wrap:wrap;gap:14px;padding-top:3px}
.req-mark{color:#d7041a;font-style:normal;margin-left:2px}
.gen-presets{display:flex;flex-wrap:wrap;gap:6px}
.chip{border:1px solid #d9d9d9;background:#fff;border-radius:999px;padding:2px 10px;font-size:12px;color:#555;cursor:pointer;line-height:1.6}
.chip:hover:not(:disabled){border-color:#d7041a;color:#d7041a}
.chip.active{border-color:#d7041a;background:#fff1f0;color:#d7041a;font-weight:600}
.chip:disabled{cursor:not-allowed;opacity:.6}
.gen-word-input{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.gen-word-input input{width:150px;border:1px solid #e5e5e5;border-radius:6px;padding:6px 10px;font-size:13px}
.gen-word-input input.invalid{border-color:#ff7875;background:#fff1f0}
/* 额外的需求：聊天式线程（决策 43）——历史正序、限高滚动，输入框固定在卡底 */
.qa-thread{max-height:360px;overflow:auto;margin:0 0 10px;padding:2px 8px;border:1px solid #f0f0f0;border-radius:8px;background:#fafafa}
.qa-empty{margin:10px 0;text-align:center}
.qa-input-row{display:flex;gap:8px}
.qa-input-row input{flex:1;border:1px solid #e5e5e5;border-radius:6px;padding:7px 10px;font-size:13px}
.qa-item{border-top:1px dashed #e8e8e8;padding:10px 0}
.qa-item:first-child{border-top:0}
.qa-q{margin:0 0 4px;font-weight:600;font-size:12.5px}
.qa-a{margin:0 0 6px;color:#555;font-size:12.5px}
.qa-item-foot{display:flex;align-items:center;gap:10px}
.qa-time{color:#aaa;font-size:11px;font-variant-numeric:tabular-nums}
.qa-pending{margin:8px 0}
.action-group{display:flex;gap:10px}
.q-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.q-why{color:#999;margin:5px 0 0;font-size:12px}
.q-suggest{margin:5px 0 0;padding:7px 9px;background:#fafafa;border-radius:6px;font-size:12px;line-height:1.6}
.q-source{color:#999}
.q-actions{display:flex;align-items:center;gap:14px;margin-top:8px;flex-wrap:wrap}
.radio{display:inline-flex;align-items:center;gap:5px;cursor:pointer}
.q-actions textarea,.spec-summary,.spec-revise input{width:100%;border:1px solid #e5e5e5;border-radius:6px;padding:6px 8px;font-size:12px;font-family:inherit}
.q-actions textarea{flex:1 1 100%}
.spec-toolbar{display:flex;flex-direction:column;align-items:stretch;gap:6px;margin-bottom:8px}
.spec-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.spec-actions .ghost{padding:5px 12px;font-size:12px;border-radius:6px}
.dirty-tip{color:#d46b08;font-size:12px}
.spec-revise{display:flex;gap:8px;margin-bottom:12px}
.spec-revise input{flex:1}
.spec-tree{margin:0;display:flex;flex-direction:column}
.spec-node{border-radius:8px}
.spec-node.open{border:1px solid #f0f0f0;background:#fafbfc}
.spec-row{display:flex;align-items:center;gap:4px;min-height:34px;padding:2px 8px 2px 2px;border-radius:7px}
.spec-row:hover{background:#f7f9fb}
.spec-node.open .spec-row{background:#fff}
.spec-row.drop-before{box-shadow:inset 0 2px 0 #d7041a}
.spec-row.drop-after{box-shadow:inset 0 -2px 0 #d7041a}
.guide{flex:none;width:18px;align-self:stretch;position:relative}
.guide.line::before{content:"";position:absolute;left:8px;top:0;bottom:0;border-left:1px solid #d9dee8}
.guide.blank::before{content:none}
.guide.elbow-mid::before{content:"";position:absolute;left:8px;top:0;bottom:0;border-left:1px solid #d9dee8}
.guide.elbow-last::before{content:"";position:absolute;left:8px;top:0;height:50%;border-left:1px solid #d9dee8}
.guide.elbow-mid::after,.guide.elbow-last::after{content:"";position:absolute;left:8px;top:50%;width:10px;border-top:1px solid #d9dee8}
.twist{flex:none;width:18px;height:18px;border:none;background:none;cursor:pointer;color:#888;font-size:11px;line-height:1;padding:0}
.twist.leaf{visibility:hidden}
.twist:not(.leaf):hover{color:#333}
.spec-num{flex:none;min-width:34px;color:#888;font-size:12px;font-variant-numeric:tabular-nums}
.spec-title{flex:1;min-width:140px;border:1px solid transparent;border-radius:6px;padding:5px 8px;font-size:13px;font-weight:600;background:transparent}
.spec-title:hover{border-color:#e5e5e5}
.spec-title:focus{border-color:#bbb;background:#fff;outline:none}
.spec-row-meta{flex:none;color:#999;font-size:11.5px;white-space:nowrap}
.row-actions{display:none;gap:2px;flex:none;align-items:center}
.spec-row:hover .row-actions,.spec-node.open .row-actions{display:flex}
.spec-detail{margin:0 8px 8px 46px;border-top:1px dashed #e8e8e8;padding:8px 2px 0}
.spec-stat{color:#999;font-size:12px;line-height:1.5}
.spec-stat.at-limit{color:#d46b08;font-weight:600}
/* 大纲区就近提示（2026-11-25）：出错原因 / 超上限取舍说明 / 满额提示 */
.spec-inline-error{margin:0 0 10px;padding:8px 12px;border:1px solid #ffccc7;border-radius:7px;background:#fff1f0;color:#c23b3b;font-size:12px;line-height:1.6;overflow-wrap:anywhere}
.spec-notice,.spec-at-limit{margin:0 0 10px;padding:8px 12px;border:1px solid #ffd591;border-radius:7px;background:#fff7e6;color:#ad6800;font-size:12px;line-height:1.6;overflow-wrap:anywhere}
.spec-notice p{margin:0}
.spec-notice p+p{margin-top:6px}
.spec-summary{margin:7px 0 5px;resize:vertical}
.spec-meta{display:flex;gap:16px;color:#777;font-size:12px;align-items:center}
.spec-meta input{width:70px;border:1px solid #e5e5e5;border-radius:5px;padding:3px 5px;margin-left:4px}
.spec-charts{display:flex;flex-direction:column;gap:5px;margin:7px 0}
.chart-row{display:flex;gap:6px;align-items:center}
.chart-row select,.chart-row input{border:1px solid #e5e5e5;border-radius:5px;padding:4px 6px;font-size:12px}
.chart-row input{flex:1}
/* 撰写页章节选择树（决策 44）：复用 .guide/.twist/.spec-num 导线与折叠钮样式 */
.pick-toolbar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:0 0 6px}
.pick-tree{margin:0 0 10px;max-height:300px;overflow:auto;display:flex;flex-direction:column}
.pick-row{display:flex;align-items:center;gap:4px;min-height:30px;padding:2px 8px 2px 2px;border-radius:7px}
.pick-row:hover{background:#f7f9fb}
.pick-label{flex:1;min-width:0;gap:6px}
.pick-label input[type=checkbox]{flex:none}
.pick-title{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.writing-head{display:flex;align-items:center;gap:12px;margin-bottom:8px;flex-wrap:wrap}
.event-log{max-height:180px;overflow:auto;border:1px solid #f0f0f0;border-radius:8px;padding:8px 10px;margin-bottom:10px;background:#fafafa}
.log-line{font-size:12px;color:#555;line-height:1.8}
.log-line.ok{color:#389e0d}
.log-line.error{color:#cf1322}
.log-time{color:#bbb;margin-right:8px}
.section-list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:6px}
.status-row{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:10px;font-size:12px;color:#555}
.h3-dot{margin-left:8px;font-weight:400;font-size:11px;color:#777;vertical-align:middle}
.stage-live-dot{margin-left:2px}
.q-skeleton{display:flex;flex-direction:column;gap:8px;margin-top:10px}
.q-skeleton-card{border:1px solid #f0f0f0;border-radius:9px;padding:12px}
.sk-line{height:12px;border-radius:6px;background:linear-gradient(90deg,#f0f0f0 25%,#e8e8e8 37%,#f0f0f0 63%);background-size:400% 100%;animation:sk-shimmer 1.4s ease infinite;margin-bottom:8px}
.q-skeleton-card .sk-line:last-child,.spec-skeleton .sk-line:last-child{margin-bottom:0}
.w60{width:60%}
.w90{width:90%}
.w40{width:40%}
.spec-skeleton{display:flex;flex-direction:column;gap:10px;margin-top:12px}
@keyframes sk-shimmer{0%{background-position:100% 50%}100%{background-position:0 50%}}
@media (prefers-reduced-motion:reduce){.sk-line{animation:none}}
.index-md{max-height:420px;overflow:auto;font-size:13px;background:#fafafa;padding:10px 12px;border-radius:8px}
.md-render{line-height:1.7;word-break:break-word}
.md-render :deep(h1){font-size:16px;font-weight:700;margin:4px 0 10px}
.md-render :deep(h2){font-size:14px;font-weight:700;margin:12px 0 6px}
.md-render :deep(h3){font-size:13px;font-weight:700;margin:10px 0 4px}
.md-render :deep(p){margin:6px 0}
.md-render :deep(ul),.md-render :deep(ol){padding-left:1.5em;margin:6px 0}
.md-render :deep(li){margin:3px 0}
.md-render :deep(table){width:100%;border-collapse:collapse;margin:8px 0;font-size:12px}
.md-render :deep(th),.md-render :deep(td){border:1px solid #e8e8e8;padding:5px 8px;text-align:left;vertical-align:top}
.md-render :deep(th){background:#f0f0f0;font-weight:600;white-space:nowrap}
.md-render :deep(code){background:#f0f0f0;padding:1px 4px;border-radius:3px;font-size:12px}
.md-render :deep(blockquote){margin:6px 0;padding:4px 10px;border-left:3px solid #e8e8e8;color:#777}
.md-render :deep(pre){white-space:pre-wrap;word-break:break-all;background:#f0f0f0;padding:8px;border-radius:6px;overflow:auto}
.preview-body{max-height:60vh;overflow:auto}
.preview-text{white-space:pre-wrap;font-family:inherit;font-size:12.5px;line-height:1.8;margin:0}
.preview-mermaid{border-left:3px solid #d9d9d9;margin:6px 0;padding:4px 10px;color:#777}
/* 写入 Word 前的样式提示面板（a-modal 内容；文案照三方约定，这里只管排版） */
.style-gate-intro{margin:0 0 10px;line-height:1.75}
.style-gate-legacy{color:#555}
.style-gate-summary{margin:0 0 10px;padding:8px 10px;border:1px solid #f0f0f0;border-radius:7px;background:#fafafa}
.style-gate-summary-head{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:4px;font-size:12px;font-weight:600}
.style-gate-summary-head .link-btn{font-weight:400}
.style-gate-lines{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:3px;font-size:12px;line-height:1.7;color:#333;word-break:break-all}
.style-gate .style-gate-state{margin:0;font-size:12px;line-height:1.7;color:#777}
.style-gate .style-gate-state.is-failed{color:#cf1322}
.style-gate .style-gate-notice{margin:0;padding:8px 10px;border:1px solid transparent;border-radius:7px;font-size:12px;line-height:1.7}
.style-gate .style-gate-notice.ok{background:#f6ffed;border-color:#b7eb8f;color:#237804}
.style-gate .style-gate-notice.error{background:#fff2f0;border-color:#ffccc7;color:#a8071a}
.style-gate-footer{display:flex;flex-wrap:wrap;align-items:center;justify-content:flex-end;gap:8px}
.style-gate-footer .ghost:disabled,.style-gate-footer .primary:disabled{opacity:.5;cursor:not-allowed}
/* 顶部区域响应式断点与暗标检查页一致（Word 任务面板默认 500px 宽，命中 560 档） */
@media (max-width:560px){.wizard-page{padding:0 8px 28px}.brand-line{margin:0 -8px}.panel-header{min-height:56px}.panel-logo{width:96px}.metric-pill{height:27px;min-width:80px;font-size:10px}.metric-pill::before{width:15px;height:18px;flex-basis:15px}.blind-card{padding:14px 12px;margin-bottom:9px;border-radius:9px}.hero-card h1{font-size:19px}.document-state{align-items:flex-start;flex-wrap:wrap}.document-name{flex-basis:100%;margin-left:14px}.stage-bar{margin-bottom:9px;border-radius:9px}}
@media (max-width:390px){.panel-header{align-items:flex-start;flex-direction:column;padding:10px 3px}.account-strip{width:100%}.metric-pill{flex:1}}
</style>
