<script setup lang="ts">
/**
 * 问题树（按文档位置组织，2026-12-24 起）：文档里从上到下，每处有问题的位置一个节点，下面挂这一处的几条问题。
 *
 * - 位置节点：文档属性 → 每一节的「页面设置」→ 页眉页脚 → 「第 N 段 + 原文摘录」→ 文本框；数据在 problemTree.ts；
 * - 点一条问题抛 select（页面：预览跳过去；插件：Word 跳过去）；预览滚动到的那个问题在这里只高亮（activeId）、跟着滚过来；
 * - 位置超过 120 个时一开始是收起的（大文档动辄上千段有问题），「全部展开 / 收起」在顶上；
 *   位置特别多（两千个以上）时分批渲染，底上的「再显示」往下翻，选中的问题在没显示出来的位置上时自动补出来。
 */
import { computed, ref, shallowRef, watch } from "vue";
import type { TreeLocation, TreeProblem } from "@/components/blind-check/problemTree";

const props = withDefaults(
  defineProps<{
    locations: TreeLocation[];
    selectedId: string | null;
    /** 预览此刻对准的那处问题：只高亮，不算选中 */
    activeId?: string | null;
    /** 一开始渲染多少个位置，其余点「再显示」（收起的位置节点每个只有一行，两千个以内一次画完） */
    batchSize?: number;
  }>(),
  { activeId: null, batchSize: 2000 },
);

const emit = defineEmits<{
  select: [id: string];
}>();

/** 位置超过这个数就默认收起 */
const COLLAPSE_THRESHOLD = 120;

const root = ref<HTMLElement | null>(null);
/** 默认开还是收 */
const defaultOpen = ref(props.locations.length <= COLLAPSE_THRESHOLD);
/** 个别位置的覆盖（点标题、点问题展开） */
const overrides = shallowRef(new Map<string, boolean>());
const shownCount = ref(props.batchSize);

const problemCount = computed(() => props.locations.reduce((sum, location) => sum + location.problems.length, 0));
const shown = computed(() => props.locations.slice(0, shownCount.value));
const remaining = computed(() => props.locations.length - shown.value.length);

/** 问题 → 所在位置的 key */
const keyOfProblem = computed(() => {
  const map = new Map<string, string>();
  for (const location of props.locations) {
    for (const problem of location.problems) map.set(problem.violation.id, location.key);
  }
  return map;
});
const activeKey = computed(() => (props.activeId ? keyOfProblem.value.get(props.activeId) ?? null : null));

function isOpen(key: string): boolean {
  const override = overrides.value.get(key);
  return override === undefined ? defaultOpen.value : override;
}

function toggle(key: string): void {
  setOverride(key, !isOpen(key));
}

function setOverride(key: string, open: boolean): void {
  const next = new Map(overrides.value);
  next.set(key, open);
  overrides.value = next;
}

function expandAll(): void {
  overrides.value = new Map();
  defaultOpen.value = true;
}

function collapseAll(): void {
  overrides.value = new Map();
  defaultOpen.value = false;
}

function choose(problem: TreeProblem): void {
  const key = keyOfProblem.value.get(problem.violation.id);
  if (key !== undefined) setOverride(key, true);
  emit("select", problem.violation.id);
}

/** 选中的那处所在的位置要开着：树里看得到它（在预览里点了文字、「下一处」翻到、一进来就选中的第一处） */
function ensureSelectedOpen(): void {
  const key = props.selectedId ? keyOfProblem.value.get(props.selectedId) : undefined;
  if (key !== undefined && !isOpen(key)) setOverride(key, true);
}

watch(() => props.selectedId, ensureSelectedOpen, { immediate: true });

// 换了一份数据：头一个位置变了才算换任务（锚点表晚一步到的时候位置还是那几处，展开 / 收起的状态要留着）
let seenFirstKey: string | null = null;
watch(
  () => props.locations,
  (list) => {
    const firstKey = list.length ? list[0].key : null;
    if (firstKey !== seenFirstKey) {
      seenFirstKey = firstKey;
      defaultOpen.value = list.length <= COLLAPSE_THRESHOLD;
      overrides.value = new Map();
      shownCount.value = props.batchSize;
    }
    ensureSelectedOpen();
  },
);

/** 选中的 / 预览对准的那处在没渲染出来的位置上：补出来 */
watch([() => props.selectedId, activeKey], ([selected, active]) => {
  const key = selected ? keyOfProblem.value.get(selected) : undefined;
  const wanted = key ?? active;
  if (!wanted) return;
  const index = props.locations.findIndex((location) => location.key === wanted);
  if (index >= shownCount.value) shownCount.value = Math.min(props.locations.length, index + 1 + props.batchSize);
});

// 预览对准的那处变了（滚动预览）：让它在树里可见
watch([activeKey, () => props.selectedId], ([key]) => {
  if (!key) return;
  // 等这一帧渲染完再找元素
  requestAnimationFrame(() => {
    const node = root.value?.querySelector<HTMLElement>(`[data-key="${CSS.escape(key)}"]`);
    if (!node) return;
    const row = node.querySelector<HTMLElement>(".problem.is-active") ?? node;
    row.scrollIntoView({ block: "nearest" });
  });
});
</script>

<template>
  <div ref="root" class="problem-tree" :data-selected="selectedId || ''" :data-active="activeId || ''">
    <div class="tree-tools">
      <button type="button" class="tool" @click="expandAll">全部展开</button>
      <button type="button" class="tool" @click="collapseAll">全部收起</button>
      <span class="tree-sum">{{ locations.length }} 处位置 · {{ problemCount }} 个问题</span>
    </div>

    <ul class="locations" role="tree" aria-label="问题列表">
      <li
        v-for="location in shown"
        :key="location.key"
        class="location"
        :class="{ 'is-open': isOpen(location.key), 'has-active': location.key === activeKey }"
        role="treeitem"
        :aria-expanded="isOpen(location.key)"
        :data-key="location.key"
      >
        <button type="button" class="loc-head" @click="toggle(location.key)">
          <span class="caret" aria-hidden="true">{{ isOpen(location.key) ? "▾" : "▸" }}</span>
          <span class="loc-text">
            <span class="loc-title">
              <span class="loc-name">{{ location.title }}</span>
              <span class="loc-count">{{ location.problems.length }}</span>
            </span>
            <span v-if="location.excerpt" class="loc-excerpt">{{ location.excerpt }}</span>
          </span>
        </button>
        <ul v-if="isOpen(location.key)" class="problems" role="group">
          <li v-for="problem in location.problems" :key="problem.violation.id">
            <button
              type="button"
              class="problem"
              :class="{
                'is-selected': problem.violation.id === selectedId,
                'is-active': problem.violation.id === activeId && problem.violation.id !== selectedId,
              }"
              :title="problem.violation.detail || undefined"
              :data-violation="problem.violation.id"
              @click="choose(problem)"
            >
              <span class="p-label">{{ problem.label }}</span>
              <span class="p-compare">
                <span class="k">要求</span><span class="v">{{ problem.expected }}</span>
                <span class="arrow" aria-hidden="true">→</span>
                <span class="k">实际</span><span class="v is-actual">{{ problem.actual }}</span>
              </span>
            </button>
          </li>
        </ul>
      </li>
    </ul>

    <button
      v-if="remaining > 0"
      type="button"
      class="more"
      @click="shownCount = Math.min(locations.length, shownCount + batchSize)"
    >
      再显示 {{ Math.min(batchSize, remaining) }} 处位置（还有 {{ remaining }} 处）
    </button>
  </div>
</template>

<style scoped>
.problem-tree {
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  min-width: 0;
}

.tree-tools {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.25rem 0.5rem;
  padding: 0 0.15rem;
}

.tool {
  padding: 0.1rem 0.5rem;
  border: 1px solid var(--line);
  border-radius: var(--r-sm);
  background: var(--bg1);
  color: var(--sub);
  font: inherit;
  font-size: 0.8rem;
  line-height: 1.5;
  cursor: pointer;
}

.tool:hover {
  background: var(--bg2);
  color: var(--text);
}

.tree-sum {
  margin-left: auto;
  font-size: 0.8rem;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}

.locations {
  margin: 0;
  padding: 0;
  list-style: none;
  min-width: 0;
}

.location {
  min-width: 0;
  border: 1px solid transparent;
  border-radius: var(--r-sm);
}

.location.has-active {
  border-color: var(--line);
  background: var(--bg2);
}

/* 位置：点标题展开 / 收起 */
.loc-head {
  display: flex;
  align-items: flex-start;
  gap: 0.4rem;
  width: 100%;
  padding: 0.35rem 0.5rem;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  min-width: 0;
}

.loc-head:hover {
  background: var(--bg2);
}

.caret {
  flex-shrink: 0;
  width: 0.8rem;
  margin-top: 0.1rem;
  color: var(--muted);
  font-size: 0.75rem;
}

.loc-text {
  display: flex;
  flex-direction: column;
  gap: 0.1rem;
  min-width: 0;
}

.loc-title {
  display: flex;
  align-items: baseline;
  gap: 0.4rem;
  min-width: 0;
  font-size: 0.9rem;
  font-weight: 500;
  color: var(--text);
  line-height: 1.5;
}

.loc-name {
  min-width: 0;
  overflow-wrap: anywhere;
}

.loc-count {
  flex-shrink: 0;
  padding: 0 0.45em;
  border-radius: 999px;
  background: var(--red-bg, rgba(213, 48, 48, 0.1));
  color: var(--red);
  font-size: 0.75rem;
  font-weight: 500;
  line-height: 1.5;
  font-variant-numeric: tabular-nums;
}

.loc-excerpt {
  color: var(--muted);
  font-size: 0.8rem;
  line-height: 1.45;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.problems {
  margin: 0 0 0.25rem;
  padding: 0 0 0.25rem 1.2rem;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 0.15rem;
}

.problem {
  display: flex;
  flex-direction: column;
  gap: 0.1rem;
  width: 100%;
  padding: 0.3rem 0.5rem;
  border: 0;
  border-left: 2px solid var(--line2);
  border-radius: var(--r-sm);
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  min-width: 0;
}

.problem:hover {
  background: var(--bg2);
}

.problem.is-active {
  background: var(--bg2);
  border-left-color: var(--amber);
}

.problem.is-selected {
  background: var(--red-bg, rgba(213, 48, 48, 0.1));
  border-left-color: var(--red);
}

.p-label,
.p-compare {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.p-label {
  font-size: 0.85rem;
  font-weight: 500;
  color: var(--text);
  line-height: 1.45;
}

.p-compare {
  font-size: 0.8rem;
  color: var(--sub);
  line-height: 1.45;
}

.k {
  color: var(--muted);
}

.v.is-actual {
  color: var(--red);
}

.arrow {
  margin: 0 0.3rem;
  color: var(--muted);
}

.more {
  margin: 0.2rem 0 0;
  padding: 0.45rem;
  border: 1px dashed var(--line);
  border-radius: var(--r-sm);
  background: transparent;
  color: var(--sub);
  font: inherit;
  font-size: 0.85rem;
  cursor: pointer;
}

.more:hover {
  background: var(--bg2);
  color: var(--text);
}
</style>
