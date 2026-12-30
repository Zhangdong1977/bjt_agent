<script setup lang="ts">
/**
 * 暗标检查报告 · 任务进行中的进度面板（任务 08）：阶段 + 已检查 N / M 项 + 当前检测项名 + 取消检查。
 *
 * 数据来自 useBlindCheckReport（进度流 / 轮询降级）。流连不上、改走轮询时只有任务状态、没有逐项计数，
 * 面板上写明「每几秒刷新一次」。
 */
import { ITEM_STATUS_TEXT } from "@/composables/useBlindCheckReport";
import type { BlindCheckProgress } from "@/composables/useBlindCheckReport";

withDefaults(
  defineProps<{
    progress: BlindCheckProgress;
    /** 阶段的一句话说明 */
    stageText: string;
    /** 已检查项占总项数的百分比 */
    percent: number;
    source: "stream" | "polling";
    cancelling: boolean;
    cancelError: string;
  }>(),
  { cancelling: false, cancelError: "" },
);

const emit = defineEmits<{
  cancel: [];
}>();

function currentStatusText(progress: BlindCheckProgress): string {
  const label = ITEM_STATUS_TEXT[progress.currentItemStatus] ?? progress.currentItemStatus;
  if (!label) return "";
  return progress.currentViolationCount > 0 ? `${label}，${progress.currentViolationCount} 条` : label;
}
</script>

<template>
  <section class="progress-panel" role="status" aria-live="polite">
    <div class="progress-head">
      <span class="pulse-dot" aria-hidden="true"></span>
      <span class="progress-title">检查进行中</span>
      <a-popconfirm title="取消这次检查？" ok-text="取消检查" cancel-text="继续检查" @confirm="emit('cancel')">
        <a-button size="small" :loading="cancelling" :disabled="cancelling">取消检查</a-button>
      </a-popconfirm>
    </div>

    <p class="stage">{{ stageText }}</p>

    <template v-if="progress.total > 0">
      <p class="counts">
        已检查 <b class="num">{{ progress.checkedCount }}</b> / {{ progress.total }} 项
      </p>
      <a-progress :percent="percent" :show-info="false" status="active" :stroke-width="6" />
      <p v-if="progress.currentLabel" class="current">
        刚检查完：{{ progress.currentLabel }}
        <span v-if="currentStatusText(progress)" class="current-status">（{{ currentStatusText(progress) }}）</span>
      </p>
    </template>
    <p v-else class="counts muted">等待第一项的检查结果…</p>

    <p v-if="source === 'polling'" class="muted small">实时进度暂时连不上，改为每几秒刷新一次状态。</p>
    <a-alert v-if="cancelError" type="error" show-icon :message="cancelError" />
  </section>
</template>

<style scoped>
.progress-panel {
  display: flex;
  flex-direction: column;
  gap: 0.6rem;
  padding: 1rem;
  border: 1px solid var(--line);
  border-radius: var(--r);
  background: var(--bg1);
  min-width: 0;
}

.progress-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.5rem;
}

.pulse-dot {
  flex-shrink: 0;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--red);
  animation: pulse 1.4s ease-in-out infinite;
}

.progress-title {
  font-weight: 600;
  color: var(--text);
}

.progress-head :deep(.ant-btn) {
  margin-left: auto;
}

.stage,
.counts,
.current {
  margin: 0;
  font-size: 0.9rem;
  color: var(--text);
  line-height: 1.55;
}

.num {
  font-variant-numeric: tabular-nums;
}

.current {
  color: var(--sub);
  overflow-wrap: anywhere;
}

.current-status {
  color: var(--muted);
}

.muted {
  color: var(--muted);
}

.small {
  font-size: 0.8rem;
}

@keyframes pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.35;
  }
}
</style>
