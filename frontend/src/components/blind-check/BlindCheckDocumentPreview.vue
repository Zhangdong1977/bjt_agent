<script setup lang="ts">
/**
 * 文档预览（2026-12-24 起）：把批注文档渲染在页面里，有问题的文字高亮；右边一栏是选中问题的详情和「本屏问题」。
 * 渲染、分页、定位书签的索引在 previewModel.ts（AnnotatedPreview），这里只管工具条、缩放和事件。
 *
 * - blob / anchors：批注文档的内容与锚点表（useAnnotatedDocument 取回）；换了文档就重新渲染；
 * - selectedId：选中哪处问题，父组件管；变了就滚过去并闪框。预览里点到有问题的文字、「上一处 / 下一处」都抛 select；
 * - active / visible：滚动时「对准的那处」和「视野里的那些」变了（父组件拿它让问题树跟着走）；
 * - 缩放默认「适合宽度」；页数是按版式估算的，和 Word 可能差一两行，所以不显示页码。
 */
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from "vue";
import type { AnnotationAnchor } from "@/api/blindCheckAnnotate";
import BlindCheckViolationRecord from "@/components/blind-check/BlindCheckViolationRecord.vue";
import type { TreeProblem } from "@/components/blind-check/problemTree";
import { AnnotatedPreview } from "@/components/blind-check/previewModel";

const props = defineProps<{
  blob: Blob | null;
  anchors: AnnotationAnchor[];
  selectedId: string | null;
  /** 选中的那条问题（右侧卡片） */
  problem: TreeProblem | null;
  /** 每处问题（按 violation_id）：「本屏问题」列表用 */
  problems: Map<string, TreeProblem>;
}>();

const emit = defineEmits<{
  select: [id: string];
  active: [id: string | null];
  visible: [ids: string[]];
}>();

/** 缩放的档位（百分比） */
const ZOOM_STEPS = [30, 40, 50, 60, 70, 80, 90, 100, 110, 125, 150, 175, 200, 250];
/** 预览区这么宽以上才放得下右边一栏 */
const RAIL_MIN_WIDTH = 1180;

const root = ref<HTMLElement | null>(null);
const host = ref<HTMLElement | null>(null);
const preview = shallowRef<AnnotatedPreview | null>(null);
const zoomPercent = ref(100);
const autoFit = ref(true);
const pageCount = ref(0);
const renderError = ref("");
const activeId = ref<string | null>(null);
const visible = ref<string[]>([]);
const wide = ref(false);
let rootObserver: ResizeObserver | null = null;

const count = computed(() => props.anchors.length);
/** 模型里的「文档顺序」是量高度之后才排好的普通数组，不是响应式的：每次通知过来记一笔，让下面几项重算 */
const sequenceVersion = ref(0);
const selectedIndex = computed(() => {
  void sequenceVersion.value;
  return props.selectedId && preview.value ? preview.value.sequence.indexOf(props.selectedId) : -1;
});
const hasPrev = computed(() => selectedIndex.value > 0);
const hasNext = computed(() => selectedIndex.value >= 0 && selectedIndex.value < count.value - 1);
const positionText = computed(() => (selectedIndex.value >= 0 ? `第 ${selectedIndex.value + 1} / ${count.value} 处` : ""));

function titleOf(id: string): string {
  const problem = props.problems.get(id);
  return problem ? `${problem.violation.location_label || ""} · ${problem.label}` : "";
}

// ---- 渲染 ----

/** 容器藏起来的时候宽度是 0：分页要量高度，等它有宽度再渲染 */
function whenLaidOut(element: HTMLElement): Promise<void> {
  return new Promise((resolve) => {
    let frames = 0;
    const check = (): void => {
      if (element.clientWidth > 0 || frames > 120) resolve();
      else {
        frames += 1;
        requestAnimationFrame(check);
      }
    };
    check();
  });
}

function syncZoom(model: AnnotatedPreview): void {
  zoomPercent.value = Math.round(model.zoom * 100);
  autoFit.value = model.autoFit;
}

let renderToken = 0;

async function render(): Promise<void> {
  // 同时只会有一份在渲染：后发的那份作废先发的（容器只有一个，先发的渲染完也已经不在页面上了）
  const token = ++renderToken;
  preview.value?.dispose();
  preview.value = null;
  pageCount.value = 0;
  visible.value = [];
  renderError.value = "";
  const blob = props.blob;
  const anchors = props.anchors;
  const element = host.value;
  if (!blob || !anchors.length || !element) return;
  await whenLaidOut(element);
  if (blob !== props.blob || element !== host.value) return;
  try {
    const model = await AnnotatedPreview.open(element, blob, anchors);
    if (token !== renderToken || blob !== props.blob || element !== host.value) {
      model.dispose();
      return;
    }
    model.onActiveChange = (id) => {
      activeId.value = id;
      emit("active", id);
    };
    model.onVisibleChange = (ids) => {
      visible.value = ids;
      sequenceVersion.value += 1;
      emit("visible", ids);
    };
    preview.value = model;
    pageCount.value = model.pageCount;
    syncZoom(model);
    model.notify();
    // 已经选着一处（比如换缩放后重新渲染）：渲染完就跳过去
    model.select(props.selectedId, true);
  } catch (err) {
    renderError.value = `文档预览渲染失败：${err instanceof Error ? err.message : String(err)}`;
  }
}

// ---- 缩放 ----

function zoomBy(direction: number): void {
  const model = preview.value;
  if (!model) return;
  const current = model.zoom * 100;
  const next = direction > 0 ? ZOOM_STEPS.find((step) => step > current + 0.5) : [...ZOOM_STEPS].reverse().find((step) => step < current - 0.5);
  if (next === undefined) return;
  model.setZoom(next / 100, false);
  syncZoom(model);
}

function fit(): void {
  const model = preview.value;
  if (!model) return;
  model.fitWidth();
  syncZoom(model);
}

/** 上一处 / 下一处：按文档顺序，到头了按钮不可点 */
function go(direction: number): void {
  const id = preview.value?.neighbor(direction);
  if (id) emit("select", id);
}

// ---- 预览里的点击 ----

/** 点在有问题的文字上：选中它。拖着划选文字不算点击。
 *  同一个字上有几条问题（整段的行距 + 这几个字的字体）时先选最具体的那条（圈住文字的），再点一下换下一条。 */
function onClick(event: MouseEvent): void {
  const model = preview.value;
  if (!model) return;
  const selection = window.getSelection();
  if (selection && !selection.isCollapsed) return;
  const hits = model.hitTest(event.clientX, event.clientY);
  if (!hits.length) return;
  emit("select", hits[(hits.indexOf(props.selectedId ?? "") + 1) % hits.length]);
}

watch(
  () => [props.blob, props.anchors],
  () => void render(),
);
watch(host, () => void render());
watch(
  () => props.selectedId,
  (id) => {
    preview.value?.select(id, true);
    sequenceVersion.value += 1;
  },
);

onMounted(() => {
  if (typeof ResizeObserver !== "undefined" && root.value) {
    rootObserver = new ResizeObserver(() => {
      wide.value = (root.value?.clientWidth ?? 0) >= RAIL_MIN_WIDTH;
    });
    rootObserver.observe(root.value);
    wide.value = root.value.clientWidth >= RAIL_MIN_WIDTH;
  }
  void render();
});

onBeforeUnmount(() => {
  rootObserver?.disconnect();
  preview.value?.dispose();
  preview.value = null;
});
</script>

<template>
  <div ref="root" class="bc-preview" :class="{ 'has-rail': wide }">
    <div class="bc-preview__toolbar">
      <div class="bc-preview__group">
        <a-button size="small" :disabled="!hasPrev" @click="go(-1)">上一处</a-button>
        <a-button size="small" :disabled="!hasNext" @click="go(1)">下一处</a-button>
        <span class="bc-preview__pos">{{ positionText }}</span>
      </div>
      <div class="bc-preview__group">
        <a-button size="small" class="bc-preview__zoom-btn" aria-label="缩小" @click="zoomBy(-1)">－</a-button>
        <span class="bc-preview__zoom">{{ zoomPercent }}%</span>
        <a-button size="small" class="bc-preview__zoom-btn" aria-label="放大" @click="zoomBy(1)">＋</a-button>
        <a-button size="small" :type="autoFit ? 'primary' : 'default'" @click="fit">适合宽度</a-button>
      </div>
      <span class="bc-preview__note">共 {{ count }} 处问题 · {{ pageCount }} 页（页数按版式估算，与 Word 可能略有出入）</span>
    </div>

    <div class="bc-preview__main">
      <!-- 这个滚动区里的内容全是 docx-preview 生成的，Vue 不接管它的子节点：提示文字放在外面 -->
      <div class="bc-preview__stage">
        <div ref="host" class="bc-preview__scroll" @click="onClick"></div>
        <p v-if="renderError" class="bc-preview__error" role="alert">{{ renderError }}</p>
      </div>

      <aside v-if="wide" class="bc-preview__rail" aria-label="问题详情">
        <p class="bc-preview__rail-title">选中的问题</p>
        <ul v-if="problem" class="bc-preview__card">
          <BlindCheckViolationRecord :violation="problem.violation" :item="problem.item" />
        </ul>
        <p v-else class="bc-preview__rail-empty">在文档或左侧列表里点一处问题，这里显示它的要求与实际情况。</p>

        <p class="bc-preview__rail-title">本屏问题 <span class="bc-preview__rail-count">{{ visible.length }}</span></p>
        <ul v-if="visible.length" class="bc-preview__list">
          <li v-for="id in visible" :key="id">
            <button
              type="button"
              class="bc-preview__item"
              :class="{ 'is-selected': id === selectedId, 'is-active': id === activeId && id !== selectedId }"
              :title="titleOf(id)"
              @click="emit('select', id)"
            >
              {{ titleOf(id) }}
            </button>
          </li>
        </ul>
        <p v-else class="bc-preview__rail-empty">滚动文档，这一栏列出当前屏幕里的问题。</p>
      </aside>
    </div>
  </div>
</template>

<!-- 全局样式：预览里的文档是 docx-preview 生成的 DOM，带不上 scoped 的属性选择器 -->
<style>
.bc-preview {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  min-width: 0;
  border: 1px solid var(--line);
  border-radius: var(--r);
  background: var(--bg1);
  overflow: hidden;
}

.bc-preview__toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.4rem 0.9rem;
  padding: 0.45rem 0.6rem;
  border-bottom: 1px solid var(--line);
  background: var(--bg1);
}

.bc-preview__group {
  display: flex;
  align-items: center;
  gap: 0.35rem;
}

.bc-preview__zoom-btn {
  min-width: 2rem;
}

.bc-preview__zoom {
  min-width: 3.2em;
  text-align: center;
  font-size: 0.85rem;
  color: var(--sub);
  font-variant-numeric: tabular-nums;
}

.bc-preview__pos {
  font-size: 0.85rem;
  color: var(--sub);
  font-variant-numeric: tabular-nums;
}

.bc-preview__note {
  margin-left: auto;
  font-size: 0.8rem;
  color: var(--muted);
}

.bc-preview__main {
  display: flex;
  flex: 1;
  min-height: 0;
  min-width: 0;
}

.bc-preview__stage {
  position: relative;
  display: flex;
  flex: 1;
  min-width: 0;
  min-height: 0;
}

.bc-preview__scroll {
  position: relative;
  flex: 1;
  min-width: 0;
  overflow: auto;
  background: var(--bg);
}

.bc-preview__error {
  position: absolute;
  top: 1rem;
  left: 1rem;
  right: 1rem;
  margin: 0;
  padding: 0.75rem 1rem;
  border: 1px solid var(--red);
  border-radius: var(--r);
  background: var(--bg1);
  color: var(--red);
  font-size: 0.9rem;
}

.bc-preview__rail {
  display: flex;
  flex: 0 0 17rem;
  flex-direction: column;
  gap: 0.5rem;
  padding: 0.6rem;
  border-left: 1px solid var(--line);
  background: var(--bg1);
  overflow: auto;
}

.bc-preview__rail-title {
  display: flex;
  align-items: baseline;
  gap: 0.4rem;
  margin: 0;
  font-size: 0.85rem;
  font-weight: 600;
  color: var(--text);
}

.bc-preview__rail-count {
  font-weight: 400;
  color: var(--sub);
  font-variant-numeric: tabular-nums;
}

.bc-preview__card {
  margin: 0;
  padding: 0;
  list-style: none;
}

.bc-preview__list {
  display: flex;
  flex-direction: column;
  gap: 0.15rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.bc-preview__item {
  display: block;
  width: 100%;
  padding: 0.3rem 0.5rem;
  border: 0;
  border-left: 2px solid var(--line2);
  border-radius: var(--r-sm);
  background: transparent;
  color: var(--sub);
  font: inherit;
  font-size: 0.82rem;
  line-height: 1.45;
  text-align: left;
  cursor: pointer;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.bc-preview__item:hover,
.bc-preview__item.is-active {
  background: var(--bg2);
  border-left-color: var(--amber);
}

.bc-preview__item.is-selected {
  background: var(--red-bg, rgba(213, 48, 48, 0.1));
  border-left-color: var(--red);
  color: var(--text);
}

.bc-preview__rail-empty {
  margin: 0;
  font-size: 0.82rem;
  line-height: 1.55;
  color: var(--muted);
}

/* ---- 文档本身 ---- */
.bc-preview-styles {
  position: absolute;
  width: 0;
  height: 0;
  overflow: hidden;
}

/* 变换不影响布局：外面这层定高，撑出滚动条 */
.bc-preview-sizer {
  position: relative;
}

.bc-preview-body {
  position: absolute;
  top: 0;
  left: 0;
  transform-origin: 0 0;
}

.bc-preview .bc-docx-wrapper {
  background: var(--bg);
  padding: 1.25rem 30px 30px;
}

/* 节级 / 文档级问题：所在页加框 + 角标 */
.bc-preview section.bc-docx.bc-flagged {
  outline: 3px solid var(--red);
  outline-offset: -3px;
}

.bc-preview section.bc-docx.bc-flagged::after {
  content: attr(data-bc-flag);
  position: absolute;
  top: 8px;
  left: 8px;
  z-index: 5;
  padding: 2px 10px;
  border-radius: 999px;
  background: var(--red);
  color: #fff;
  font-size: 12px;
  line-height: 20px;
}

/* 没有文字的定位点（空段落等） */
.bc-preview .bc-point {
  display: inline-block;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--amber);
  vertical-align: middle;
}

.bc-preview .bc-point.bc-point-selected {
  background: var(--red);
  box-shadow: 0 0 0 4px rgba(213, 48, 48, 0.25);
}

/* 跳转后闪两下的框 */
.bc-preview .bc-flash {
  position: absolute;
  pointer-events: none;
  border: 2px solid var(--red);
  border-radius: 3px;
  box-shadow: 0 0 0 4px rgba(213, 48, 48, 0.18);
  animation: bc-flash 0.9s ease-in-out 2;
}

@keyframes bc-flash {
  0%,
  100% {
    opacity: 0;
  }
  50% {
    opacity: 1;
  }
}
</style>
