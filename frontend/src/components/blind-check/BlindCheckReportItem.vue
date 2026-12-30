<script setup lang="ts">
/**
 * 暗标检查报告 · 一个检测项那一行（任务 08）：名称、数量、状态，下面是它的记录。
 *
 * - 报告接口每项只带前 10 条记录，默认就展开显示；「加载全部」走 GET /tasks/{id}/violations 按检测项分页
 *   （每页 200 条），取到 total 为止；
 * - 每个检测项最多存 5000 条，超出只截断存储、数量仍是真实总数（truncated）：页面上写明「另有 N 条未逐条列出」；
 * - 四种状态都用它渲染：不通过 → 记录；需人工确认 / 暂不支持 / 不适用 / 未设置 → 说明文字（覆盖说明、实际值概况）。
 */
import { computed, ref } from "vue";
import { getBlindCheckViolations } from "@/api/blindCheck";
import type { BlindCheckItemResult, BlindCheckViolation } from "@/api/blindCheck";
import { apiErrorText } from "@/utils/apiError";
import {
  ITEM_STATUS_LABELS,
  ITEM_STATUS_TAG_COLORS,
  LOAD_ALL_PAGE_SIZE,
  expectedText,
} from "@/components/blind-check/reportDisplay";
import BlindCheckViolationRecord from "@/components/blind-check/BlindCheckViolationRecord.vue";

const props = withDefaults(
  defineProps<{
    item: BlindCheckItemResult;
    taskId: string;
    /** 有记录时默认展开 */
    defaultOpen?: boolean;
  }>(),
  { defaultOpen: true },
);

const open = ref(props.defaultOpen);
/** 「加载全部」取回的完整列表；null = 还没加载，用报告里带的那几条 */
const loadedAll = ref<BlindCheckViolation[] | null>(null);
const loading = ref(false);
const loadedCount = ref(0);
const loadError = ref("");

const total = computed(() => props.item.violation_count ?? 0);
const hasRecords = computed(() => props.item.status === "failed" && (total.value > 0 || props.item.violations.length > 0));
const records = computed(() => loadedAll.value ?? props.item.violations);
/** 存下来的记录条数（每个检测项最多 5000） */
const storedCount = computed(() => (loadedAll.value ? loadedAll.value.length : props.item.violations.length));
const needLoadAll = computed(() => hasRecords.value && !loadedAll.value && total.value > props.item.violations.length);
const hiddenCount = computed(() => Math.max(0, total.value - storedCount.value));
const expected = computed(() => expectedText(props.item));
const statusLabel = computed(() => ITEM_STATUS_LABELS[props.item.status] ?? props.item.status);
const statusColor = computed(() => ITEM_STATUS_TAG_COLORS[props.item.status] ?? "default");

/** 没有得出结论的检测项：一句话说明为什么（服务端的覆盖说明；没有就按状态给一句） */
const note = computed(() => {
  if (props.item.coverage_note) return props.item.coverage_note;
  if (props.item.status === "skipped") return "这一项没有设置要求，或已停用，本次没有检查";
  if (props.item.status === "not_supported") return "这一项目前还不能自动检查，请对照要求人工核对";
  if (props.item.status === "not_applicable") return "文档里没有这类内容，本项不适用";
  if (props.item.status === "needs_confirmation") return "这一项没法自动下结论，请对照要求人工核对";
  return "";
});

/** 不通过的检测项也可能带覆盖说明（记录被截断、另有判不准的部分）：有记录时单独列在记录下面 */
const coverageNote = computed(() => (hasRecords.value ? props.item.coverage_note || "" : ""));

function toggle(): void {
  if (!hasRecords.value) return;
  open.value = !open.value;
}

/** 按检测项分页取全部记录：每页 200 条，从第 0 条取到 total（报告里带的前几条会被同一批覆盖，顺序一致） */
async function loadAll(): Promise<void> {
  if (loading.value) return;
  loading.value = true;
  loadError.value = "";
  loadedCount.value = 0;
  const taskId = props.taskId;
  const query = { group_key: props.item.group_key, item_key: props.item.item_key };
  try {
    const collected: BlindCheckViolation[] = [];
    const seen = new Set<string>();
    for (let offset = 0; ; ) {
      const page = await getBlindCheckViolations(taskId, { ...query, offset, limit: LOAD_ALL_PAGE_SIZE });
      if (taskId !== props.taskId) return;
      for (const violation of page.items) {
        if (!seen.has(violation.id)) {
          seen.add(violation.id);
          collected.push(violation);
        }
      }
      offset += page.items.length;
      loadedCount.value = collected.length;
      if (page.items.length === 0 || offset >= page.total) break;
    }
    loadedAll.value = collected;
    open.value = true;
  } catch (err) {
    loadError.value = apiErrorText(err) || "加载记录失败，请稍后重试";
  } finally {
    loading.value = false;
  }
}
</script>

<template>
  <li class="item">
    <!-- 有记录：点标题行展开 / 收起；没有记录：只是一行，不可点（不用禁用的按钮，读屏软件不会把它念成「不可用」） -->
    <button
      v-if="hasRecords"
      type="button"
      class="item-head clickable"
      :aria-expanded="open"
      @click="toggle"
    >
      <span class="caret" aria-hidden="true">{{ open ? "▾" : "▸" }}</span>
      <span class="item-name">{{ item.label }}</span>
      <a-tag class="status-tag" :color="statusColor">{{ statusLabel }}</a-tag>
      <span class="count">{{ total }} 条记录</span>
    </button>
    <div v-else class="item-head">
      <span class="item-name">{{ item.label }}</span>
      <a-tag class="status-tag" :color="statusColor">{{ statusLabel }}</a-tag>
    </div>

    <div v-if="open" class="item-body">
      <p v-if="hasRecords" class="req-line">
        <span class="k">要求</span>{{ expected }}
        <template v-if="item.actual_summary">
          <span class="sep">｜</span><span class="k">实际</span>{{ item.actual_summary }}
        </template>
      </p>
      <ul v-if="hasRecords" class="records">
        <BlindCheckViolationRecord v-for="violation in records" :key="violation.id" :violation="violation" :item="item" />
      </ul>
      <p v-if="!hasRecords && note" class="note">{{ note }}</p>
      <p v-if="!hasRecords && !note && item.actual_summary" class="note">实际：{{ item.actual_summary }}</p>
      <p v-if="coverageNote" class="note">{{ coverageNote }}</p>
      <p v-if="hasRecords && loadedAll && item.truncated && hiddenCount > 0" class="note">
        另有 {{ hiddenCount }} 条未逐条列出（每个检查项最多保留 5000 条记录，数量按实际计）
      </p>
      <div v-if="needLoadAll" class="load-row">
        <a-button size="small" :loading="loading" @click="loadAll">
          {{ loading ? `正在加载…（已加载 ${loadedCount} 条）` : `加载全部（共 ${total} 条）` }}
        </a-button>
      </div>
      <a-alert v-if="loadError" type="error" show-icon :message="loadError" />
    </div>
  </li>
</template>

<style scoped>
.item {
  min-width: 0;
  border: 1px solid var(--line);
  border-radius: var(--r);
  background: var(--bg1);
  overflow: hidden;
}

.item-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.4rem 0.5rem;
  width: 100%;
  padding: 0.55rem 0.75rem;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: default;
  min-width: 0;
}

.item-head.clickable {
  cursor: pointer;
}

.item-head.clickable:hover {
  background: var(--bg2);
}

.caret {
  flex-shrink: 0;
  width: 0.9rem;
  color: var(--muted);
  font-size: 0.8rem;
}

.item-name {
  font-weight: 500;
  color: var(--text);
  min-width: 0;
  overflow-wrap: anywhere;
}

.status-tag {
  flex-shrink: 0;
  margin-inline-end: 0;
}

.count {
  font-size: 0.85rem;
  color: var(--red);
  font-variant-numeric: tabular-nums;
  margin-left: auto;
}

.item-body {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  padding: 0 0.75rem 0.75rem;
  min-width: 0;
}

.req-line,
.note {
  margin: 0;
  font-size: 0.85rem;
  line-height: 1.55;
  color: var(--sub);
  overflow-wrap: anywhere;
}

.k {
  color: var(--muted);
  margin-right: 0.25rem;
}

.sep {
  margin: 0 0.4rem;
  color: var(--line2);
}

.note {
  color: var(--muted);
}

.records {
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.load-row {
  display: flex;
  flex-wrap: wrap;
}
</style>
