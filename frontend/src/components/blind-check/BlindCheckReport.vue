<script setup lang="ts">
/**
 * 暗标检查报告（任务 08；2026-12-24 起按文档位置组织）：一个任务从进度到报告，数据获取自带（useBlindCheckReport）。
 *
 * - props.taskId 必填；任务没结束时显示进度（进度流，连不上就轮询），结束后拉报告；
 *   失败 / 取消 / 找不到任务（404）各有可读的状态区；
 * - 发现了问题时是「左边问题树、右边文档预览」两栏（mode="page"，容器够宽；窄了上下排）：
 *   问题树按文档位置从上到下列出每处有问题的位置和它的几条问题（BlindCheckProblemTree），点一条，预览跳过去、
 *   有问题的文字高亮（BlindCheckDocumentPreview）；滚动预览时树里跟着高亮；
 * - mode="plugin"（嵌在 Word 插件的任务面板里）：只有单栏问题树，点一条问题让 Word 跳到那一处（locate），
 *   不放预览、不下载批注文档——插件里不在文档上加任何标注；
 * - 需人工确认单列、不计入问题数量；暂不支持 / 不适用 / 未设置的项与已通过的项各收在一个折叠区；
 * - 只依赖全局 CSS 变量，500px 窄面板（插件）与桌面都能用：views/BlindCheckReportView.vue 是它的页面壳，
 *   插件端页面（任务 23）直接嵌 <BlindCheckReport mode="plugin" … />。
 */
import { computed, onBeforeUnmount, onMounted, ref, toRef, watch } from "vue";
import type { BlindCheckItemResult, BlindCheckItemStatus } from "@/api/blindCheck";
import type { AnnotationAnchor } from "@/api/blindCheckAnnotate";
import { reportTimeOf, sectionOf, taskStatusColor, taskStatusLabel } from "@/components/blind-check/reportDisplay";
import { buildProblemTree, type TreeProblem } from "@/components/blind-check/problemTree";
import BlindCheckProgressPanel from "@/components/blind-check/BlindCheckProgressPanel.vue";
import BlindCheckReportItem from "@/components/blind-check/BlindCheckReportItem.vue";
import BlindCheckViolationRecord from "@/components/blind-check/BlindCheckViolationRecord.vue";
import BlindCheckProblemTree from "@/components/blind-check/BlindCheckProblemTree.vue";
import BlindCheckDocumentPreview from "@/components/blind-check/BlindCheckDocumentPreview.vue";
import AnnotatedDocumentDownload from "@/components/blind-check/AnnotatedDocumentDownload.vue";
import { CANCEL_REASON_TEXT, useBlindCheckReport } from "@/composables/useBlindCheckReport";
import { useAnnotatedDocument } from "@/composables/useAnnotatedDocument";
import { useBlindCheckAllViolations } from "@/composables/useBlindCheckAllViolations";

const props = withDefaults(
  defineProps<{
    taskId: string;
    /** 显示「返回」按钮（点击抛 back）；嵌在插件面板里时可以关掉 */
    showBack?: boolean;
    /** plugin = 嵌在 Word 插件的任务面板里：单栏问题树，点问题让 Word 跳过去；不放预览、不下载 */
    mode?: "page" | "plugin";
    /** 插件模式：点一条问题时让 Word 跳到那一处。跳不了时返回一句原因，跳成了返回空串 */
    locate?: (problem: TreeProblem) => Promise<string>;
  }>(),
  { showBack: true, mode: "page", locate: undefined },
);

const emit = defineEmits<{
  back: [];
  /** 任务到了终态（completed / failed / cancelled）。用量在任务收尾时才结算，嵌它的页面据此刷新余额条 */
  finished: [phase: "completed" | "failed" | "cancelled"];
}>();

const {
  task,
  phase,
  progress,
  progressSource,
  stageText,
  progressPercent,
  report,
  reportLoading,
  errorText,
  cancelReason,
  loadError,
  reportError,
  cancelError,
  cancelling,
  reload,
  loadReport,
  cancelCheck,
} = useBlindCheckReport(toRef(props, "taskId"));

// 到了终态就告诉外面一次（挂载时已经结束的任务也算）：结算在任务收尾时才落地，顶部有余额条的页面
// （插件面板 views/BlindCheckPluginView.vue）要在这之后刷新余额
watch(
  phase,
  (current) => {
    if (current === "completed" || current === "failed" || current === "cancelled") emit("finished", current);
  },
  { immediate: true },
);

// ---- 头部 ----

const documentName = computed(() => task.value?.document_name || "待检文档");
const schemeName = computed(() => task.value?.scheme_name || "—");
const statusText = computed(() => taskStatusLabel(task.value?.status));
const statusColor = computed(() => taskStatusColor(task.value?.status));
const checkedTime = computed(() => reportTimeOf(task.value));

// ---- 报告的分区 ----

const problemCount = computed(() => report.value?.summary.total_violations ?? 0);
const isPlugin = computed(() => props.mode === "plugin");
const zeroViolations = computed(() => report.value !== null && problemCount.value === 0);
const autoCheckedCount = computed(() =>
  allItems.value.filter((item) => item.status === "passed" || item.status === "failed").length,
);

/** 所有检测项（跨分组，按报告给的顺序） */
const allItems = computed(() => report.value?.groups.flatMap((group) => group.items) ?? []);
const needsConfirmation = computed(() =>
  allItems.value.filter((item) => sectionOf(item.status) === "needs_confirmation"),
);

/** 没有自动检查出结论的项：暂不支持 → 不适用 → 未设置或已停用 */
const UNCHECKED_ORDER: BlindCheckItemStatus[] = ["not_supported", "not_applicable", "skipped"];
const unchecked = computed(() =>
  allItems.value
    .filter((item) => sectionOf(item.status) === "unchecked")
    .sort((a, b) => UNCHECKED_ORDER.indexOf(a.status) - UNCHECKED_ORDER.indexOf(b.status)),
);
const uncheckedOpen = ref(false);
const passed = computed(() => allItems.value.filter((item) => sectionOf(item.status) === "passed"));
const passedOpen = ref(false);

type ItemRow = Pick<BlindCheckItemResult, "id" | "status" | "label">;

// 报告换了（重新加载 / 切换任务）：零违规时把「未自动检查的项」直接摊开，让人看到哪些没查
watch(report, (current) => {
  uncheckedOpen.value = !!current && (current.summary.total_violations ?? 0) === 0;
  passedOpen.value = false;
});

// ---- 问题树 + 文档预览 ----

/** 全部违规记录（报告接口每项只带前几条，问题树要按文档位置排，得全部取回） */
const allViolations = useBlindCheckAllViolations(toRef(props, "taskId"), problemCount);
/** 批注文档（内容 + 每处问题落在哪的锚点表）：预览用内容，问题树的定位和插件跳转用锚点表 */
const annotated = useAnnotatedDocument(toRef(props, "taskId"), () => report.value !== null && problemCount.value > 0, {
  withBlob: !isPlugin.value,
});

const NO_ANCHORS: AnnotationAnchor[] = [];
const anchors = computed(() => annotated.meta.value?.anchors ?? NO_ANCHORS);
const locations = computed(() => {
  const violations = allViolations.violations.value;
  if (!violations || !allItems.value.length) return [];
  return buildProblemTree(allItems.value, violations, anchors.value);
});
/** 每处问题（按 violation_id）：预览右侧的「本屏问题」、选中的那条详情都用它查 */
const problemById = computed(() => {
  const map = new Map<string, TreeProblem>();
  for (const location of locations.value) {
    for (const problem of location.problems) map.set(problem.violation.id, problem);
  }
  return map;
});
/** 存下来的记录没那么多（每个检查项最多 5000 条）：多出来的总数只能写一句 */
const unlistedCount = computed(() => {
  const violations = allViolations.violations.value;
  return violations ? Math.max(0, problemCount.value - violations.length) : 0;
});

const selectedId = ref<string | null>(null);
/** 预览此刻对准的那处（滚动预览时变）：问题树里跟着高亮，不算选中 */
const activeId = ref<string | null>(null);
const selectedProblem = computed(() => (selectedId.value ? problemById.value.get(selectedId.value) ?? null : null));

/** 放不放文档预览：插件面板不放；没发现问题就没有可渲染的批注文档 */
const showPreview = computed(() => !isPlugin.value && report.value !== null && problemCount.value > 0);

// 插件：让 Word 跳过去
const locateBusy = ref(false);
const locateError = ref("");

/** 选中一处问题：预览跳过去；`locate` 为真且在插件里，让 Word 也跳过去（点树、点「重新定位」才跳，自动选中不跳） */
function select(id: string | null, locate = true): void {
  selectedId.value = id;
  if (locate && id && isPlugin.value) void locateInWord();
}

async function locateInWord(): Promise<void> {
  const problem = selectedProblem.value;
  if (!problem || !props.locate || locateBusy.value) return;
  locateBusy.value = true;
  locateError.value = "";
  const id = problem.violation.id;
  try {
    const reason = await props.locate(problem);
    if (id === selectedId.value) locateError.value = reason || "";
  } catch {
    // locate 自己把原因写在返回值里；抛出来的算「跳不了」，不把技术细节给用户
    if (id === selectedId.value) locateError.value = "Word 里没能跳到这一处，请确认插件已更新到最新版本";
  } finally {
    locateBusy.value = false;
  }
}

// 换了任务：选中状态清掉
watch(() => props.taskId, () => {
  selectedId.value = null;
  activeId.value = null;
  locateError.value = "";
});

// 问题列表到位：还没有选中的（或选中的不在这一份里）就选第一处
watch(locations, (list) => {
  if (!list.length) {
    selectedId.value = null;
    return;
  }
  if (!selectedId.value || !problemById.value.has(selectedId.value)) select(list[0].problems[0].violation.id, false);
});

// ---- 两栏还是上下排 ----

const layout = ref<HTMLElement | null>(null);
/** 容器这么宽以上才并排（树 22rem + 预览至少 36rem） */
const COLUMNS_MIN_WIDTH = 960;
const twoColumns = ref(false);
/** 并排时两栏各自滚动：整块的高度按视口算，页面本身不再滚动 */
const layoutHeight = ref(0);
let layoutObserver: ResizeObserver | null = null;

function relayout(): void {
  const element = layout.value;
  if (!element) return;
  twoColumns.value = element.clientWidth >= COLUMNS_MIN_WIDTH;
  const top = element.getBoundingClientRect().top + window.scrollY;
  layoutHeight.value = Math.max(360, window.innerHeight - top - 24);
}

watch(layout, (element) => {
  layoutObserver?.disconnect();
  layoutObserver = null;
  if (element && typeof ResizeObserver !== "undefined") {
    layoutObserver = new ResizeObserver(relayout);
    layoutObserver.observe(element);
  }
  relayout();
});

const layoutStyle = computed(() =>
  showPreview.value && twoColumns.value && layoutHeight.value ? { height: `${layoutHeight.value}px` } : undefined,
);

onMounted(() => window.addEventListener("resize", relayout));
onBeforeUnmount(() => {
  window.removeEventListener("resize", relayout);
  layoutObserver?.disconnect();
});

// ---- 状态区的文案 ----

const failureText = computed(() => errorText.value || task.value?.error_message || "检查未能完成");
const cancelText = computed(
  () =>
    errorText.value
    || (cancelReason.value && CANCEL_REASON_TEXT[cancelReason.value])
    || task.value?.error_message
    || "检查已取消",
);

const needsConfirmationCount = (items: ItemRow[]): number => items.length;
</script>

<template>
  <div class="blind-check-report" :class="{ 'is-plugin': isPlugin }">
    <!-- 读取任务 -->
    <div v-if="phase === 'loading'" class="state-box" role="status">
      <a-spin />
      <p class="state-text">正在读取检查任务…</p>
    </div>

    <!-- 任务进行中：头部 + 进度 -->
    <template v-else-if="phase === 'running'">
      <header class="report-head">
        <div class="head-bar">
          <a-button v-if="showBack" size="small" @click="emit('back')">返回</a-button>
          <a-tag :color="statusColor">{{ statusText }}</a-tag>
        </div>
        <h1 class="doc-name">{{ documentName }}</h1>
        <dl class="meta">
          <div class="meta-row">
            <dt>检查方案</dt>
            <dd>{{ schemeName }}</dd>
          </div>
        </dl>
      </header>

      <BlindCheckProgressPanel
        :progress="progress"
        :stage-text="stageText"
        :percent="progressPercent"
        :source="progressSource"
        :cancelling="cancelling"
        :cancel-error="cancelError"
        @cancel="cancelCheck"
      />
    </template>

    <!-- 已结束：头部 + 报告 -->
    <template v-else-if="phase === 'completed'">
      <header class="report-head" :class="{ 'is-compact': report && problemCount > 0 }">
        <div class="head-main">
          <a-button v-if="showBack" size="small" @click="emit('back')">返回</a-button>
          <a-tag :color="statusColor">{{ statusText }}</a-tag>
          <h1 class="doc-name" :title="documentName">{{ documentName }}</h1>
        </div>
        <dl class="meta">
          <div class="meta-row">
            <dt>检查时间</dt>
            <dd>{{ checkedTime }}</dd>
          </div>
          <div class="meta-row">
            <dt>检查方案</dt>
            <dd>{{ schemeName }}</dd>
          </div>
          <div class="meta-row">
            <dt>问题数量</dt>
            <dd class="problem">
              <b class="problem-count" :class="{ 'is-zero': problemCount === 0 }">{{ report ? problemCount : "—" }}</b>
              <span v-if="report" class="problem-unit">处</span>
            </dd>
          </div>
        </dl>
        <!-- 下载批注文档（任务 20 的组件）：和预览里渲染的是同一份文件；插件里不放（不在文档上加标注，也不需要下载） -->
        <AnnotatedDocumentDownload
          v-if="!isPlugin"
          class="head-download"
          :task-id="taskId"
          :available="showPreview"
          compact
        />
      </header>

      <div v-if="!report && reportLoading" class="state-box" role="status">
        <a-spin />
        <p class="state-text">正在加载检查报告…</p>
      </div>
      <a-alert v-else-if="!report && reportError" type="error" show-icon :message="reportError">
        <template #action>
          <a-button size="small" @click="loadReport">重试</a-button>
        </template>
      </a-alert>
      <template v-else-if="report">
        <!-- 零违规：直接说没发现问题，同时把没自动检查的项摊开（没查到不等于合规） -->
        <section v-if="zeroViolations" class="zero-box" role="status">
          <p class="zero-title">未发现问题</p>
          <p class="zero-text">
            已自动检查 {{ autoCheckedCount }} 个检查项，没有发现不符合要求的地方。
            <template v-if="needsConfirmation.length">
              另有 {{ needsConfirmationCount(needsConfirmation) }} 项需人工确认、没有计入问题数量。
            </template>
            <template v-else-if="unchecked.length">以下检查项本次没有自动检查。</template>
          </p>
        </section>

        <div
          ref="layout"
          class="report-layout"
          :class="{
            'has-preview': showPreview,
            'is-columns': showPreview && twoColumns,
            'is-stacked': showPreview && !twoColumns,
          }"
          :style="layoutStyle"
        >
          <aside class="tree-pane" :class="{ 'is-scroll': showPreview }">
            <!-- 插件：选中问题的详情 + 让 Word 跳过去 -->
            <section v-if="isPlugin && problemCount > 0" class="plugin-detail">
              <p class="plugin-tip">点下面的问题，Word 会跳到文档里对应的位置。</p>
              <ul v-if="selectedProblem" class="item-list">
                <BlindCheckViolationRecord :violation="selectedProblem.violation" :item="selectedProblem.item" />
              </ul>
              <div v-if="locateError" class="plugin-locate-error" role="alert">
                <span>{{ locateError }}</span>
                <a-button size="small" :loading="locateBusy" @click="locateInWord">重新定位</a-button>
              </div>
            </section>

            <!-- 问题树（按文档位置） -->
            <template v-if="problemCount > 0">
              <a-alert v-if="allViolations.error.value" type="error" show-icon :message="allViolations.error.value">
                <template #action>
                  <a-button size="small" @click="allViolations.load()">重试</a-button>
                </template>
              </a-alert>
              <div v-else-if="!allViolations.violations.value" class="state-box" role="status">
                <a-spin />
                <p class="state-text">正在加载问题列表…</p>
              </div>
              <BlindCheckProblemTree
                v-else-if="locations.length"
                :locations="locations"
                :selected-id="selectedId"
                :active-id="activeId"
                @select="select($event, true)"
              />
              <p v-else class="report-section-hint">没有逐条的违规记录。</p>
              <p v-if="unlistedCount > 0" class="report-section-hint">
                另有 {{ unlistedCount }} 处问题没有逐条列出（每个检查项最多保留 5000 条记录，数量按实际计）。
              </p>
            </template>

            <!-- 需人工确认：单列，不计入问题数量 -->
            <section v-if="needsConfirmation.length" class="report-section">
              <h2 class="report-section-title">
                需人工确认<span class="report-section-count">{{ needsConfirmationCount(needsConfirmation) }} 项</span>
              </h2>
              <p class="report-section-hint">
                这些检查项没法自动下结论，没有计入问题数量。归不出类、判不准不等于符合要求，请对照要求人工核对。
              </p>
              <ul class="item-list">
                <BlindCheckReportItem
                  v-for="item in needsConfirmation"
                  :key="item.id"
                  :item="item"
                  :task-id="taskId"
                  :default-open="true"
                />
              </ul>
            </section>

            <!-- 暂不支持 / 不适用 / 未设置或已停用：折在一个区里 -->
            <section v-if="unchecked.length" class="report-section">
              <button
                type="button"
                class="fold-head"
                :aria-expanded="uncheckedOpen"
                @click="uncheckedOpen = !uncheckedOpen"
              >
                <span class="caret" aria-hidden="true">{{ uncheckedOpen ? "▾" : "▸" }}</span>
                <span class="fold-title">未自动检查的项</span>
                <span class="report-section-count">{{ unchecked.length }} 项</span>
                <span class="fold-hint">暂不支持、不适用、未设置或已停用</span>
              </button>
              <template v-if="uncheckedOpen">
                <p class="report-section-hint">这些检查项本次没有得出结论，不算通过。</p>
                <ul class="item-list">
                  <BlindCheckReportItem
                    v-for="item in unchecked"
                    :key="item.id"
                    :item="item"
                    :task-id="taskId"
                    :default-open="true"
                  />
                </ul>
              </template>
            </section>

            <!-- 通过且没有记录的检查项 -->
            <section v-if="passed.length" class="report-section">
              <button type="button" class="fold-head" :aria-expanded="passedOpen" @click="passedOpen = !passedOpen">
                <span class="caret" aria-hidden="true">{{ passedOpen ? "▾" : "▸" }}</span>
                <span class="fold-title">已通过的检查项</span>
                <span class="report-section-count">{{ passed.length }} 项</span>
              </button>
              <ul v-if="passedOpen" class="item-list">
                <BlindCheckReportItem
                  v-for="item in passed"
                  :key="item.id"
                  :item="item"
                  :task-id="taskId"
                  :default-open="false"
                />
              </ul>
            </section>
          </aside>

          <!-- 文档预览：有问题的文字高亮，节级问题所在页加框 -->
          <section v-if="showPreview" class="preview-pane">
            <div v-if="annotated.error.value && !annotated.blob.value" class="state-box state-box--failed" role="alert">
              <p class="state-title">文档预览出不来</p>
              <p class="state-text">{{ annotated.error.value }}</p>
              <p class="state-note">左侧的问题列表不受影响，可以照着位置在原稿里找。</p>
              <div class="state-actions">
                <a-button type="primary" @click="annotated.load()">重试</a-button>
              </div>
            </div>
            <div v-else-if="!annotated.blob.value" class="state-box" role="status">
              <a-spin />
              <p class="state-text">正在生成批注文档（每处问题一条批注，大文档要几秒钟）…</p>
            </div>
            <BlindCheckDocumentPreview
              v-else
              :blob="annotated.blob.value"
              :anchors="anchors"
              :selected-id="selectedId"
              :problem="selectedProblem"
              :problems="problemById"
              @select="select($event, true)"
              @active="activeId = $event"
            />
          </section>
        </div>
      </template>
    </template>

    <!-- 检查失败 -->
    <section v-else-if="phase === 'failed'" class="state-box state-box--failed" role="alert">
      <p class="state-title">检查未能完成</p>
      <p class="state-text">{{ failureText }}</p>
      <p class="state-note">可以返回上一步，重新发起检查。</p>
      <div v-if="showBack" class="state-actions">
        <a-button type="primary" @click="emit('back')">返回重新发起</a-button>
      </div>
    </section>

    <!-- 检查被取消 -->
    <section v-else-if="phase === 'cancelled'" class="state-box state-box--cancelled" role="status">
      <p class="state-title">检查已取消</p>
      <p class="state-text">{{ cancelText }}</p>
      <div v-if="showBack" class="state-actions">
        <a-button @click="emit('back')">返回</a-button>
      </div>
    </section>

    <!-- 任务不存在或不是本人的（接口 404） -->
    <section v-else-if="phase === 'not_found'" class="state-box" role="status">
      <p class="state-title">找不到这个检查任务</p>
      <p class="state-text">任务不存在，或者不是当前账号发起的检查。</p>
      <div v-if="showBack" class="state-actions">
        <a-button @click="emit('back')">返回</a-button>
      </div>
    </section>

    <!-- 其它读取失败：可重试 -->
    <section v-else-if="phase === 'error'" class="state-box state-box--failed" role="alert">
      <p class="state-title">读取检查任务失败</p>
      <p class="state-text">{{ loadError }}</p>
      <div class="state-actions">
        <a-button type="primary" @click="reload">重试</a-button>
        <a-button v-if="showBack" @click="emit('back')">返回</a-button>
      </div>
    </section>
  </div>
</template>

<style scoped>
/* 只用全局 CSS 变量；不写死宽度，500px 窄面板与桌面都能用 */
.blind-check-report {
  display: flex;
  flex-direction: column;
  gap: 1rem;
  min-width: 0;
}

.blind-check-report.is-plugin {
  gap: 0.75rem;
}

/* ---- 头部 ---- */
.report-head {
  display: flex;
  flex-direction: column;
  gap: 0.6rem;
  padding: 1rem;
  border: 1px solid var(--line);
  border-radius: var(--r);
  background: var(--bg1);
  min-width: 0;
}

/* 发现了问题时压成几行：把高度留给下面的两栏 */
.report-head.is-compact {
  padding: 0.6rem 0.9rem;
  gap: 0.3rem;
}

.head-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
  min-width: 0;
}

.head-main {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  min-width: 0;
}

.doc-name {
  margin: 0;
  font-size: 1.15rem;
  font-weight: 700;
  line-height: 1.4;
  color: var(--text);
  overflow-wrap: anywhere;
  min-width: 0;
}

.is-compact .doc-name {
  flex: 1 1 auto;
  font-size: 1rem;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 元信息：宽时并排、窄时自动换成一行一条 */
.meta {
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem 1.5rem;
  margin: 0;
  min-width: 0;
}

.is-compact .meta {
  gap: 0.1rem 1.5rem;
}

.meta-row {
  display: flex;
  flex: 1 1 14rem;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 0.15rem 0.5rem;
  min-width: 0;
  font-size: 0.9rem;
  line-height: 1.6;
}

.is-compact .meta-row {
  flex: 0 1 auto;
  font-size: 0.85rem;
}

.meta-row dt {
  flex-shrink: 0;
  color: var(--muted);
}

.meta-row dd {
  margin: 0;
  color: var(--text);
  min-width: 0;
  overflow-wrap: anywhere;
}

.head-download {
  align-self: flex-start;
}

.problem {
  display: inline-flex;
  align-items: baseline;
  gap: 0.25rem;
}

.problem-count {
  font-size: 1.3rem;
  line-height: 1.2;
  color: var(--red);
  font-variant-numeric: tabular-nums;
}

.problem-count.is-zero {
  color: var(--green);
}

.problem-unit {
  color: var(--sub);
}

/* ---- 问题树 + 文档预览 ---- */
.report-layout {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  min-width: 0;
}

.report-layout.is-columns {
  flex-direction: row;
  align-items: stretch;
}

.tree-pane {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  min-width: 0;
}

/* 两栏（或上下排）时树在自己的框里滚动；插件里、没发现问题时跟着页面走 */
.tree-pane.is-scroll {
  padding: 0.6rem;
  border: 1px solid var(--line);
  border-radius: var(--r);
  background: var(--bg1);
  overflow: auto;
  max-height: 32rem;
}

.is-columns .tree-pane {
  flex: 0 0 22rem;
  max-height: none;
}

.preview-pane {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 24rem;
}

.is-columns .preview-pane {
  flex: 1 1 0;
  min-height: 0;
}

.is-stacked .preview-pane {
  height: 70vh;
}

.preview-pane > .state-box,
.preview-pane > :deep(.bc-preview) {
  flex: 1;
}

/* ---- 插件：选中问题的详情 ---- */
.plugin-detail {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  padding: 0.6rem;
  border: 1px solid var(--line);
  border-left: 3px solid var(--red);
  border-radius: var(--r);
  background: var(--bg1);
  min-width: 0;
}

.plugin-tip {
  margin: 0;
  font-size: 0.85rem;
  line-height: 1.55;
  color: var(--muted);
}

.plugin-locate-error {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.5rem;
  font-size: 0.85rem;
  line-height: 1.55;
  color: var(--red);
}

/* ---- 报告的各个区（类名带 report- 前缀：全局 common.css 里已有 .section / .section-title，不能撞） ---- */
.report-section {
  display: flex;
  flex-direction: column;
  gap: 0.6rem;
  min-width: 0;
}

.report-section-title {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 0.5rem;
  margin: 0;
  font-size: 1rem;
  font-weight: 600;
  color: var(--text);
}

.report-section-count {
  font-size: 0.85rem;
  font-weight: 400;
  color: var(--sub);
  font-variant-numeric: tabular-nums;
}

.report-section-hint {
  margin: 0;
  font-size: 0.85rem;
  line-height: 1.55;
  color: var(--muted);
  overflow-wrap: anywhere;
}

.item-list {
  display: flex;
  flex-direction: column;
  gap: 0.6rem;
  margin: 0;
  padding: 0;
  min-width: 0;
  list-style: none;
}

.fold-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.35rem 0.6rem;
  width: 100%;
  padding: 0.65rem 0.85rem;
  border: 1px solid var(--line);
  border-radius: var(--r);
  background: var(--bg1);
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  min-width: 0;
}

.fold-head:hover {
  background: var(--bg2);
}

.caret {
  flex-shrink: 0;
  width: 0.9rem;
  color: var(--muted);
  font-size: 0.8rem;
}

.fold-title {
  font-weight: 600;
  color: var(--text);
  min-width: 0;
}

.fold-hint {
  margin-left: auto;
  font-size: 0.85rem;
  color: var(--muted);
}

/* ---- 零违规 / 各种状态区 ---- */
.zero-box {
  padding: 1rem;
  border: 1px solid var(--line);
  border-left: 4px solid var(--green);
  border-radius: var(--r);
  background: var(--green-bg);
  min-width: 0;
}

.zero-title {
  margin: 0;
  font-size: 1.05rem;
  font-weight: 600;
  color: var(--green);
}

.zero-text {
  margin: 0.35rem 0 0;
  font-size: 0.9rem;
  line-height: 1.6;
  color: var(--sub);
  overflow-wrap: anywhere;
}

.state-box {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 0.5rem;
  padding: 1.25rem;
  border: 1px solid var(--line);
  border-radius: var(--r);
  background: var(--bg1);
  min-width: 0;
}

.state-box--failed {
  border-left: 4px solid var(--red);
}

.state-box--cancelled {
  border-left: 4px solid var(--amber);
}

.state-title {
  margin: 0;
  font-size: 1.05rem;
  font-weight: 600;
  color: var(--text);
}

.state-text {
  margin: 0;
  font-size: 0.9rem;
  line-height: 1.6;
  color: var(--sub);
  overflow-wrap: anywhere;
}

.state-note {
  margin: 0;
  font-size: 0.85rem;
  color: var(--muted);
}

.state-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
  margin-top: 0.25rem;
}
</style>
