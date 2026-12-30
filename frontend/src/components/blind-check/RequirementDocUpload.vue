<script setup lang="ts">
/**
 * 暗标检查（方案化流程）· 上传要求文档：把暗标要求文档（甚至整本招标文件）交给 AI 解析成检查项（任务 10）。
 *
 * - 调 POST /api/blind-check/scheme/parse-document（同步接口）：后端抽文字 → 定位暗标相关章节 → 分块交给
 *   粘贴解析（任务 05）再合并。文档不落库、不做 OCR；解析不扣积分；
 * - 解析结果先留在本组件里给用户看摘要（识别出几项、定位到哪几处、有什么说明），用户点「使用这批检查项」
 *   才 `parsed` 给父组件——整本招标文件解析出来的东西比粘贴更容易不合适（传错文件、要求写在扫描页里），
 *   不确认就覆盖编辑器里已有的列表不划算；
 * - 对外与 RequirementPasteBox 一致：`disabled` prop、`parsed` 事件带整个结果（items + unparsed + notes，
 *   外加 document 与 requirement_text），加载与错误状态都在组件里展示、不往外抛；
 *   v-model 是要求原文：使用时写成服务端定位到的原文，发起检查时随检查项一起提交。
 *
 * 不接路由；装进页面壳在任务 08。
 */
import { computed, onBeforeUnmount, ref } from "vue";
import { Upload, message } from "ant-design-vue";
import { InboxOutlined } from "@ant-design/icons-vue";
import axios from "axios";
import {
  blindCheckRequirementDocWarning,
  parseBlindCheckRequirementDocument,
  SCHEME_DOC_MAX_BYTES,
  SCHEME_DOC_PARSE_TIMEOUT_MS,
} from "@/api/blindCheckScheme";
import type { SchemeDocumentParseResponse } from "@/api/blindCheckScheme";
import { apiErrorText } from "@/utils/apiError";

const props = withDefaults(
  defineProps<{
    /** 父组件要求整体不可操作（例如正在发起检查） */
    disabled?: boolean;
  }>(),
  { disabled: false },
);

const emit = defineEmits<{
  /** 用户点了「使用这批检查项」。一条都没识别出时没有这个按钮，也就不触发 */
  parsed: [result: SchemeDocumentParseResponse];
}>();

/** 要求原文：使用时写成服务端定位到的原文，发起检查时随检查项一起提交（requirement_text） */
const text = defineModel<string>({ default: "" });

/** idle（选文件，或上一次出错 / 取消之后）→ uploading → parsing（服务端定位 + 解析，没有进度）→ done */
const phase = ref<"idle" | "uploading" | "parsing" | "done">("idle");
const fileName = ref("");
const fileSize = ref(0);
const percent = ref(0);
const loaded = ref(0);
const total = ref(0);
const elapsed = ref(0);
const result = ref<SchemeDocumentParseResponse | null>(null);
const applied = ref(false);
const errorMsg = ref("");
let controller: AbortController | null = null;
let timer: ReturnType<typeof setInterval> | null = null;
let progressWatch: ReturnType<typeof setTimeout> | null = null;
let disposed = false;
/** 请求发出后这么久还一次上传进度都没收到，就当传完了（浏览器不一定报进度：小文件、个别适配器） */
const UPLOAD_SILENT_MS = 3000;

const busy = computed(() => phase.value === "uploading" || phase.value === "parsing");
const canApply = computed(
  () => !!result.value && result.value.items.length > 0 && !applied.value && !props.disabled,
);

/** 一句话摘要：「识别出 12 个检查项，3 句未解析；文档 312 页，定位到 9 处暗标相关内容」 */
const summaryText = computed(() => {
  const response = result.value;
  if (!response) return "";
  const info = response.document;
  const size = info.kind === "pdf" ? `${info.pages ?? 0} 页` : `${info.paragraphs ?? 0} 段`;
  return (
    `识别出 ${response.items.length} 个检查项` +
    (response.unparsed.length ? `，${response.unparsed.length} 句未解析` : "") +
    `；文档 ${size}，定位到 ${info.regions.length} 处暗标相关内容`
  );
});

/** 定位到的区间标签；多的时候只列前几个 */
const REGION_LABELS_SHOWN = 6;
const regionLabels = computed(() => (result.value?.document.regions ?? []).map((region) => region.label));
const regionText = computed(() => {
  const labels = regionLabels.value;
  const shown = labels.slice(0, REGION_LABELS_SHOWN).join("、");
  return labels.length > REGION_LABELS_SHOWN ? `${shown} 等 ${labels.length} 处` : shown;
});

/** 服务端的说明（逐条列出）：哪几处没解析、有没有截断、几页读不到…… */
const notes = computed(() => result.value?.notes ?? []);

/** 结果下面逐行列出的内容：定位到哪几处 + 服务端的说明 */
const detailLines = computed(() => {
  const lines: string[] = [];
  if (regionLabels.value.length) lines.push(`定位到：${regionText.value}`);
  return [...lines, ...notes.value];
});

function formatBytes(value: number): string {
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} M`;
  return `${(value / 1024 / 1024 / 1024).toFixed(2)} G`;
}

function startTimer() {
  elapsed.value = 0;
  timer = setInterval(() => {
    elapsed.value += 1;
  }, 1000);
}

function stopTimer() {
  if (timer) {
    clearInterval(timer);
    timer = null;
  }
}

// 解析阶段结束（出结果、出错、取消）后回到选文件：换一份文件不用先点「重新选择」
function finish(phaseAfter: "idle" | "done") {
  stopTimer();
  if (progressWatch) {
    clearTimeout(progressWatch);
    progressWatch = null;
  }
  controller = null;
  phase.value = phaseAfter;
}

function handleBeforeUpload(file: File) {
  // 不交给 antd 自动上传，也不进它的文件列表（显示由本组件自己管）
  void parse(file);
  return Upload.LIST_IGNORE;
}

async function parse(file: File) {
  if (busy.value) {
    message.warning("一次只解析一份文件，请等当前这份解析完或先取消");
    return;
  }
  const warning = blindCheckRequirementDocWarning(file);
  if (warning) {
    // 本地就不合规：清掉上一次的结果、回到选文件，提示留在下面
    result.value = null;
    applied.value = false;
    phase.value = "idle";
    errorMsg.value = warning;
    return;
  }
  errorMsg.value = "";
  result.value = null;
  applied.value = false;
  fileName.value = file.name;
  fileSize.value = file.size;
  percent.value = 0;
  loaded.value = 0;
  total.value = file.size;
  controller = new AbortController();
  phase.value = "uploading";
  // 兜底：浏览器不一定报上传进度（小文件、个别适配器）。请求发出后这么久还一次进度都没收到，就当传完了，按「解析中」计时
  progressWatch = setTimeout(() => {
    if (phase.value === "uploading" && loaded.value === 0) {
      phase.value = "parsing";
      startTimer();
    }
  }, UPLOAD_SILENT_MS);
  try {
    const response = await parseBlindCheckRequirementDocument(file, {
      signal: controller.signal,
      onUploadProgress: (event) => {
        if (event.total) {
          total.value = event.total;
          loaded.value = event.loaded;
          percent.value = Math.round((event.loaded / event.total) * 100);
        } else {
          // 总长度未知（lengthComputable 为 false）：只显示已上传的字节数
          loaded.value = event.loaded;
        }
        // 请求体发完了，剩下的时间是服务端在定位章节、调 AI 解析——没有进度，只计时
        if (phase.value === "uploading" && (!event.total || event.loaded >= event.total)) {
          phase.value = "parsing";
          startTimer();
        }
      },
    });
    result.value = response;
    finish("done");
  } catch (err) {
    finish("idle");
    if (axios.isCancel(err)) {
      if (!disposed) message.info("已取消解析");
    } else {
      errorMsg.value = describeError(err);
    }
  }
}

/** 失败原因：后端的 detail 是可直接展示的文案（类型 / 大小 / 扫描件 / AI 超时……）；
 *  没有可展示的 detail 时（网关给的、浏览器给的），按状态码与错误码各给一句 */
function describeError(err: unknown): string {
  const detail = apiErrorText(err);
  if (detail) return detail;
  const failure = err as { code?: string; response?: { status?: number } } | null;
  const status = failure?.response?.status;
  if (status === 413) {
    return `文件过大，上传要求文档最大支持 ${Math.round(SCHEME_DOC_MAX_BYTES / 1024 / 1024)} MB；扫描件本期不支持，请把要求文字粘贴进来`;
  }
  if (status === 504) {
    return "服务器处理超时。整本招标文件可以只导出暗标要求所在的那几页再上传，或把要求文字粘贴进来";
  }
  if (failure?.code === "ECONNABORTED" || failure?.code === "ETIMEDOUT") {
    return (
      `解析超时（超过 ${Math.round(SCHEME_DOC_PARSE_TIMEOUT_MS / 1000 / 60)} 分钟）。` +
      "整本招标文件可以只导出暗标要求所在的那几页再上传，或把要求文字粘贴进来"
    );
  }
  if (status) return "解析失败，请稍后重试";
  return "连接不上服务器，请检查网络后重试";
}

function cancel() {
  controller?.abort();
}

function apply() {
  if (!canApply.value || !result.value) return;
  text.value = result.value.requirement_text;
  applied.value = true;
  emit("parsed", result.value);
}

function reset() {
  if (busy.value) return;
  result.value = null;
  applied.value = false;
  errorMsg.value = "";
  fileName.value = "";
  fileSize.value = 0;
  phase.value = "idle";
}

// 组件被卸载时请求还在途：取消掉，别让结果回到一个已经不存在的组件（也不再弹「已取消」的提示）
onBeforeUnmount(() => {
  disposed = true;
  controller?.abort();
  stopTimer();
  if (progressWatch) clearTimeout(progressWatch);
});
</script>

<template>
  <div class="requirement-doc-upload">
    <!-- 选中了文件：上传中 / 解析中 / 已出结果 -->
    <div v-if="phase !== 'idle'" class="doc-panel">
      <div class="doc-header">
        <p class="filename">{{ fileName }}</p>
        <span v-if="phase === 'done'" class="doc-status">{{ result?.document.located ? "已解析" : "已读取" }}</span>
      </div>

      <div v-if="phase === 'uploading'" class="progress-block">
        <div class="progress-row">
          <span>上传中 {{ percent }}%</span>
          <span class="progress-side">
            <span class="upload-bytes">{{ formatBytes(loaded) }} / {{ formatBytes(total) }}</span>
            <a-button type="link" size="small" @click="cancel">取消</a-button>
          </span>
        </div>
        <a-progress :percent="percent" status="active" :show-info="false" :stroke-width="6" />
      </div>

      <div v-else-if="phase === 'parsing'" class="progress-block">
        <div class="progress-row">
          <span>上传完成，正在定位暗标要求并交给 AI 解析… 已等待 {{ elapsed }} 秒</span>
          <a-button type="link" size="small" @click="cancel">取消</a-button>
        </div>
        <a-progress :percent="100" status="active" :show-info="false" :stroke-width="6" />
      </div>

      <p v-else class="doc-meta">{{ formatBytes(fileSize) }}；解析不扣积分</p>
    </div>

    <a-upload-dragger
      v-else
      accept=".docx,.pdf,.txt"
      :multiple="false"
      :show-upload-list="false"
      :disabled="disabled"
      :before-upload="handleBeforeUpload"
    >
      <p class="ant-upload-drag-icon">
        <inbox-outlined />
      </p>
      <p class="ant-upload-text">点击或拖拽上传暗标要求文档</p>
      <p class="ant-upload-hint">
        支持 DOCX、PDF、TXT，最大 30 MB；可以是暗标要求那几页，也可以是整本招标文件，会自动找出暗标要求所在的章节
      </p>
    </a-upload-dragger>

    <p v-if="phase === 'idle'" class="parse-hint">
      由 AI 解析，不扣积分；只传要求那几页通常几十秒，整本招标文件要一两分钟，中途可以取消。扫描件读不出文字，请把要求文字粘贴进来
    </p>

    <a-alert v-if="errorMsg" type="error" show-icon :message="errorMsg" />

    <template v-else-if="result">
      <!-- 没定位到暗标要求：不编造检查项，如实说 -->
      <a-alert
        v-if="!result.document.located"
        type="warning"
        show-icon
        message="这份文档里没有找到暗标要求"
      >
        <template #description>
          <div v-for="line in detailLines" :key="line">{{ line }}</div>
        </template>
      </a-alert>
      <a-alert
        v-else-if="!result.items.length"
        type="warning"
        show-icon
        message="定位到了提到「暗标」的内容，但没有识别出检查项"
      >
        <template #description>
          <div v-for="line in detailLines" :key="line">{{ line }}</div>
        </template>
      </a-alert>
      <a-alert
        v-else
        :type="applied ? 'success' : 'info'"
        show-icon
        :message="applied ? `${summaryText}，已加入检查项列表；请逐项核对后再发起检查` : summaryText"
      >
        <template #description>
          <div v-for="line in detailLines" :key="line">{{ line }}</div>
        </template>
      </a-alert>
    </template>

    <div v-if="result" class="parse-row">
      <a-button v-if="result.items.length" type="primary" :disabled="!canApply" @click="apply">
        {{ applied ? "已使用这批检查项" : "使用这批检查项" }}
      </a-button>
      <a-button :disabled="disabled" @click="reset">换一份文件</a-button>
      <span v-if="!result.items.length" class="parse-hint">可以换一份含暗标编制要求的文件，或把要求文字粘贴进来</span>
    </div>
  </div>
</template>

<style scoped>
.requirement-doc-upload {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
}

.doc-panel {
  padding: 0.75rem 1rem;
  border: 1px solid var(--line);
  border-radius: var(--r2);
  background: var(--bg1);
}

.doc-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
}

.filename {
  margin: 0;
  font-weight: 500;
  color: var(--text);
  word-break: break-all;
}

.doc-status {
  flex-shrink: 0;
  padding: 0.125rem 0.5rem;
  border-radius: var(--r-sm);
  font-size: 0.8rem;
  background: var(--green-bg);
  color: var(--green);
}

.progress-block {
  margin-top: 0.5rem;
}

.progress-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.75rem;
  margin-bottom: 0.25rem;
  font-size: 0.85rem;
  color: var(--muted);
}

.progress-side {
  display: flex;
  align-items: center;
  gap: 0.5rem;
}

.upload-bytes {
  font-variant-numeric: tabular-nums;
}

.doc-meta {
  margin: 0.25rem 0 0;
  font-size: 0.85rem;
  color: var(--muted);
}

.parse-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.75rem;
}

.parse-hint {
  margin: 0;
  font-size: 0.85rem;
  color: var(--muted);
}
</style>
