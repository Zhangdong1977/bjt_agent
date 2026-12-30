<script setup lang="ts">
/**
 * 暗标检查报告 · 一个分组（任务 08）：分组名 + 问题数量 + 下面不通过的检测项。
 *
 * 报告按「分组 > 检测项 > 记录」三级展示，这里是第一级。通过 / 需人工确认 / 没有自动检查的检测项
 * 不在分组里重复出现：它们各自收在报告页专门的区里（见 BlindCheckReport.vue）。
 */
import { computed, ref } from "vue";
import type { BlindCheckReportGroup } from "@/api/blindCheck";
import BlindCheckReportItem from "@/components/blind-check/BlindCheckReportItem.vue";

const props = withDefaults(
  defineProps<{
    group: BlindCheckReportGroup;
    taskId: string;
    /** 分组默认展开；检测项的记录也跟着默认展开 */
    defaultOpen?: boolean;
  }>(),
  { defaultOpen: true },
);

const open = ref(props.defaultOpen);

const failedItems = computed(() => props.group.items.filter((item) => item.status === "failed"));

const totalCount = computed(() => failedItems.value.reduce((sum, item) => sum + (item.violation_count ?? 0), 0));
</script>

<template>
  <section class="group">
    <button type="button" class="group-head" :aria-expanded="open" @click="open = !open">
      <span class="caret" aria-hidden="true">{{ open ? "▾" : "▸" }}</span>
      <span class="group-name">{{ group.group_label }}</span>
      <span class="group-count">{{ totalCount }} 条问题</span>
    </button>
    <ul v-if="open" class="items">
      <BlindCheckReportItem
        v-for="item in failedItems"
        :key="item.id"
        :item="item"
        :task-id="taskId"
        :default-open="defaultOpen"
      />
    </ul>
  </section>
</template>

<style scoped>
.group {
  min-width: 0;
  border: 1px solid var(--line);
  border-radius: var(--r);
  background: var(--bg1);
  overflow: hidden;
}

.group-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.35rem 0.6rem;
  width: 100%;
  padding: 0.65rem 0.85rem;
  border: 0;
  background: var(--bg2);
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  min-width: 0;
}

.caret {
  flex-shrink: 0;
  width: 0.9rem;
  color: var(--muted);
  font-size: 0.8rem;
}

.group-name {
  font-size: 0.95rem;
  font-weight: 600;
  color: var(--text);
  min-width: 0;
  overflow-wrap: anywhere;
}

.group-count {
  font-size: 0.85rem;
  color: var(--red);
  font-variant-numeric: tabular-nums;
}

.items {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  margin: 0;
  padding: 0.6rem;
  list-style: none;
}
</style>
