<script setup lang="ts">
/**
 * 下载暗标检查的批注文档（任务 20）：检查完成后，把带批注的文档副本下载到本机。
 *
 * - 批注文档在用户第一次点击时才由服务端生成（每处问题一条批注，标在有问题的文字上，2026-12-24 起）；
 *   之后再到同一个任务拿的是同一份文件。首次点击期间按钮显示「正在生成…」。
 * - 下载接口要带登录态，所以用 axios 取回内容再交给浏览器保存，不能用 `<a href>` 直接打开。
 * - 批注文档是原稿的副本，只用来对照问题；修改仍然要在原稿上做——提示「批注文档是副本，请以原稿为准」。
 *
 * 父组件在任务完成且发现问题时传 `available = true`（任务 08 把它装进报告页，历史列表的「批注文档」一列也用它）。
 * `compact`：放进报告页头部时的样子（小号按钮，提示收进悬停提示）。
 */
import { ref } from "vue";
import {
  createAnnotatedDocument,
  fetchAnnotatedDocument,
  saveBlobAsFile,
} from "@/api/blindCheckAnnotate";
import { annotateErrorText } from "@/composables/useAnnotatedDocument";

const props = withDefaults(
  defineProps<{
    /** 暗标检查任务 id */
    taskId: string;
    /** 任务已完成且检查发现了问题：此时才能生成、下载批注文档 */
    available: boolean;
    compact?: boolean;
  }>(),
  { compact: false },
);

const generating = ref(false);
const downloading = ref(false);
const errorMsg = ref("");
const doneText = ref("");

/** 固定提示 */
const NOTICE = "批注文档是副本，请以原稿为准";

async function download(): Promise<void> {
  if (!props.available || generating.value || downloading.value) return;
  errorMsg.value = "";
  doneText.value = "";
  generating.value = true;
  try {
    // 第一次点击时服务端在这里生成批注文档
    const meta = await createAnnotatedDocument(props.taskId);
    generating.value = false;
    downloading.value = true;
    const blob = await fetchAnnotatedDocument(props.taskId);
    saveBlobAsFile(blob, meta.file_name);
    doneText.value = `已下载 ${meta.file_name}（${meta.comment_count} 条批注）`;
  } catch (err) {
    errorMsg.value = await annotateErrorText(err);
  } finally {
    generating.value = false;
    downloading.value = false;
  }
}
</script>

<template>
  <!-- 报告页头部：一个小按钮，提示收进悬停提示 -->
  <span v-if="compact" class="annotated-download is-compact">
    <a-tooltip :title="available ? NOTICE : '检查完成且发现问题时，可以下载带批注的文档副本'">
      <a-button size="small" :disabled="!available" :loading="generating || downloading" @click="download">
        <template v-if="generating">正在生成…</template>
        <template v-else-if="downloading">正在下载…</template>
        <template v-else>下载批注文档</template>
      </a-button>
    </a-tooltip>
    <a-tooltip v-if="errorMsg" :title="errorMsg">
      <a-button size="small" danger @click="download">批注文档没下载成，点此重试</a-button>
    </a-tooltip>
  </span>

  <div v-else class="annotated-download">
    <div class="download-row">
      <a-button
        type="primary"
        :disabled="!available"
        :loading="generating || downloading"
        @click="download"
      >
        <template v-if="generating">正在生成…</template>
        <template v-else-if="downloading">正在下载…</template>
        <template v-else>下载批注文档</template>
      </a-button>
      <span class="download-notice">{{ NOTICE }}</span>
    </div>
    <span v-if="!available" class="download-hint">检查完成且发现问题时，可以下载带批注的文档副本</span>
    <span v-else-if="doneText && !errorMsg" class="download-done">{{ doneText }}</span>
    <a-alert v-if="errorMsg" class="download-error" type="error" show-icon :message="errorMsg">
      <template #action>
        <a-button size="small" @click="download">重试</a-button>
      </template>
    </a-alert>
  </div>
</template>

<style scoped>
.annotated-download {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
}

.annotated-download.is-compact {
  flex-direction: row;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.5rem;
}

.download-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.75rem;
}

.download-notice {
  font-size: 0.85rem;
  color: var(--muted);
}

.download-hint,
.download-done {
  font-size: 0.85rem;
  color: var(--muted);
  word-break: break-all;
}
</style>
