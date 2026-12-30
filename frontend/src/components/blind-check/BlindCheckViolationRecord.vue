<script setup lang="ts">
/**
 * 暗标检查报告 · 一条违规记录（任务 08）：位置 + 原文摘录 +「要求 → 实际」+ 说明。
 *
 * 要求值取所属检查项的 expected_display（缺时用要求原文 raw），实际值取记录自己的 actual_display
 * （缺时用检查项的 actual_summary）——取法在 reportDisplay.ts，与检查项那一行共用。
 */
import { computed } from "vue";
import type { BlindCheckItemResult, BlindCheckViolation } from "@/api/blindCheck";
import { actualText, expectedText } from "@/components/blind-check/reportDisplay";

const props = defineProps<{
  violation: BlindCheckViolation;
  /** 这条记录所属的检查项（取要求值与实际值概况） */
  item: BlindCheckItemResult;
}>();

const expected = computed(() => expectedText(props.item));
const actual = computed(() => actualText(props.violation, props.item));
</script>

<template>
  <li class="record">
    <div class="record-head">
      <span class="location">{{ violation.location_label || "位置未标注" }}</span>
    </div>
    <blockquote v-if="violation.excerpt" class="excerpt">{{ violation.excerpt }}</blockquote>
    <p class="compare">
      <span class="pair">
        <span class="k">要求</span>
        <span class="v expected">{{ expected }}</span>
      </span>
      <span class="arrow" aria-hidden="true">→</span>
      <span class="pair">
        <span class="k">实际</span>
        <span class="v actual">{{ actual }}</span>
      </span>
    </p>
    <p v-if="violation.detail" class="detail">{{ violation.detail }}</p>
  </li>
</template>

<style scoped>
.record {
  padding: 0.6rem 0.75rem;
  border: 1px solid var(--line);
  border-left: 3px solid var(--line2);
  border-radius: var(--r-sm);
  background: var(--bg1);
  overflow-wrap: anywhere;
}

.record-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.5rem;
  min-width: 0;
}

.location {
  font-size: 0.85rem;
  font-weight: 500;
  color: var(--text);
  min-width: 0;
}

.excerpt {
  margin: 0.4rem 0 0;
  padding: 0.3rem 0.6rem;
  border-left: 2px solid var(--line2);
  background: var(--bg2);
  color: var(--sub);
  font-size: 0.85rem;
  line-height: 1.55;
  white-space: pre-wrap;
}

.compare {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.25rem 0.5rem;
  margin: 0.4rem 0 0;
  font-size: 0.85rem;
  min-width: 0;
}

.pair {
  display: inline-flex;
  align-items: baseline;
  gap: 0.3rem;
  min-width: 0;
  max-width: 100%;
}

.k {
  flex-shrink: 0;
  color: var(--muted);
}

.v {
  min-width: 0;
  word-break: break-word;
}

.expected {
  color: var(--sub);
}

.actual {
  color: var(--red);
  font-weight: 500;
}

.arrow {
  color: var(--muted);
}

.detail {
  margin: 0.3rem 0 0;
  color: var(--sub);
  font-size: 0.85rem;
  line-height: 1.55;
  white-space: pre-wrap;
}
</style>
