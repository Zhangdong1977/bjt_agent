<script setup lang="ts">
/**
 * 暗标检查（方案化流程）的第一步：上传待检文档并发起检查（任务 06）。
 *
 * - 选文件即上传（POST /api/documents/blind-check，本期只收 docx），拿到待检文档 id；
 * - 「开始检查」用父组件传入的检查项发起（POST /api/blind-check/scheme/tasks）：检查项只提交 raw，
 *   机器值由服务端按检测项目录规范化；计费看方案（任务 35）：启用的检查项都不产生模型 / OCR 用量时
 *   本次检查免费、不预检余额，其余照旧预检余额并按用量计费——这里在按钮旁提前说明是哪一种；
 * - 发起之后的进度与报告不在本组件（任务 08 的报告页），这里只把任务抛给父组件。
 */
import { computed, onBeforeUnmount, ref } from "vue";
import { Upload, message } from "ant-design-vue";
import { InboxOutlined } from "@ant-design/icons-vue";
import {
  SCHEME_FREE_SUPPORT_MODES,
  blindCheckUploadWarning,
  startSchemeBlindCheckTask,
  uploadBlindCheckDocument,
} from "@/api/blindCheck";
import type { BlindCheckBillingMode, BlindCheckDocument, BlindCheckTask } from "@/api/blindCheck";
import { getBlindCheckSchemeCatalog } from "@/api/blindCheckScheme";
import type { CheckItemInput, SchemeSourceKind, SupportMode } from "@/api/blindCheckScheme";
import { apiErrorText } from "@/utils/apiError";

const props = withDefaults(
  defineProps<{
    /** 确认过的检查项；发起时服务端按 raw 重新规范化，这里不带机器值 */
    items: CheckItemInput[];
    /** 方案名称；留空时用待检文档的文件名（去扩展名） */
    schemeName?: string;
    sourceKind: SchemeSourceKind;
    /** 官方方案的 id（sourceKind = official 时） */
    officialSchemeId?: string | null;
    /** 粘贴 / 上传要求：用户确认时所依据的要求原文 */
    requirementText?: string | null;
    /** 父组件要求整体不可操作（例如编辑器还在解析） */
    disabled?: boolean;
  }>(),
  { schemeName: "", officialSchemeId: null, requirementText: null, disabled: false },
);

const emit = defineEmits<{
  /** 待检文档上传成功 */
  uploaded: [document: BlindCheckDocument];
  /** 检查已发起 */
  started: [task: BlindCheckTask];
}>();

const document = ref<BlindCheckDocument | null>(null);
const uploading = ref(false);
const uploadPercent = ref(0);
const uploadLoaded = ref(0);
const uploadTotal = ref(0);
const starting = ref(false);
const errorMsg = ref("");

const enabledCount = computed(() => props.items.filter((item) => item.enabled !== false).length);

// ---- 本次检查免不免费（任务 35）：依据只能是服务端给的检测项目录支持方式，不在前端硬编码哪些项免费 ----
/** 「分组:检测项」→ 目录里的支持方式；目录取到之前为 null */
const supportModes = ref<Map<string, SupportMode> | null>(null);
/** 模块级缓存：同一页面里多次挂载不重复请求；失败就清掉，下次挂载再试 */
let catalogModesRequest: Promise<Map<string, SupportMode>> | null = null;

function fetchSupportModes(): Promise<Map<string, SupportMode>> {
  if (!catalogModesRequest) {
    catalogModesRequest = getBlindCheckSchemeCatalog()
      .then((response) => {
        const modes = new Map<string, SupportMode>();
        for (const group of response.groups) {
          for (const item of group.items) modes.set(`${group.key}:${item.item_key}`, item.support_mode);
        }
        return modes;
      })
      .catch((error: unknown) => {
        catalogModesRequest = null;
        throw error;
      });
  }
  return catalogModesRequest;
}

let disposed = false;
fetchSupportModes()
  .then((modes) => {
    if (!disposed) supportModes.value = modes;
  })
  .catch(() => {
    // 目录取不到：不预判为免费（保守）；发起时以服务端的预检与响应里的 billing 为准
  });
onBeforeUnmount(() => {
  disposed = true;
});

/** 本次检查的计费方式预判：启用的检查项全是免费用量的才是 free；目录没取到、没有启用的项、
 *  有项对不上目录或要用模型 / OCR → paid。目录没取到时为 null（不显示计费提示）。 */
const billingMode = computed<BlindCheckBillingMode | null>(() => {
  const modes = supportModes.value;
  if (!modes || enabledCount.value === 0) return null;
  const enabled = props.items.filter((item) => item.enabled !== false);
  const free = enabled.every((item) => {
    const mode = modes.get(`${item.group_key}:${item.item_key}`);
    return mode !== undefined && SCHEME_FREE_SUPPORT_MODES.includes(mode);
  });
  return free ? "free" : "paid";
});

const billingHint = computed(() => {
  if (billingMode.value === "free") return "本次检查免费";
  if (billingMode.value === "paid") return "含需要 AI 研判的检查项，按用量计费";
  return "开始时预检余额并计费";
});

/** 「开始检查」不可点的原因；空串 = 可以发起 */
const blockedReason = computed(() => {
  if (uploading.value) return "文档上传中";
  if (!document.value) return "请先上传待检文档";
  if (enabledCount.value === 0) return "至少启用一个检查项才能发起检查";
  return "";
});

function formatBytes(value: number): string {
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} M`;
  return `${(value / 1024 / 1024 / 1024).toFixed(2)} G`;
}

function handleBeforeUpload(file: File) {
  // 不交给 antd 自动上传，也不进它的文件列表（显示由本组件自己管）
  void upload(file);
  return Upload.LIST_IGNORE;
}

async function upload(file: File) {
  errorMsg.value = "";
  const warning = blindCheckUploadWarning(file);
  if (warning) {
    errorMsg.value = warning;
    message.warning(warning);
    return;
  }
  uploading.value = true;
  uploadPercent.value = 0;
  uploadLoaded.value = 0;
  uploadTotal.value = file.size;
  document.value = null;
  try {
    const uploaded = await uploadBlindCheckDocument(file, (event) => {
      if (event.total) {
        uploadTotal.value = event.total;
        uploadLoaded.value = event.loaded;
        uploadPercent.value = Math.round((event.loaded / event.total) * 100);
      } else {
        // 总长度未知（lengthComputable 为 false）：只显示已上传的字节数
        uploadLoaded.value = event.loaded;
      }
    });
    uploadPercent.value = 100;
    document.value = uploaded;
    emit("uploaded", uploaded);
  } catch (err) {
    // 后端的 detail 是可直接展示的文案（扩展名 / 文件头 / 大小）
    errorMsg.value = apiErrorText(err) || "上传失败，请重试";
  } finally {
    uploading.value = false;
  }
}

function clearDocument() {
  document.value = null;
  uploadPercent.value = 0;
  errorMsg.value = "";
}

function schemeName(): string {
  const trimmed = props.schemeName.trim();
  if (trimmed) return trimmed;
  const filename = document.value?.original_filename ?? "";
  return filename.replace(/\.[^.]+$/, "") || "暗标检查方案";
}

/**
 * 只整理约定里的字段再发：缺省值补齐，出处里的空位补 null。
 * 机器值（value / display）由服务端算——类型上没有这两个字段，服务端也不收；
 * 约定以后补的字段原样带过去，不在这里丢。
 */
function toRequestItems(items: CheckItemInput[]): CheckItemInput[] {
  return items.map((item) => ({
    ...item,
    raw: item.raw ?? null,
    enabled: item.enabled ?? true,
    source: {
      ...item.source,
      scheme_id: item.source.scheme_id ?? null,
      quote: item.source.quote ?? null,
      where: item.source.where ?? null,
    },
  }));
}

async function start() {
  if (!document.value || blockedReason.value || props.disabled || starting.value) return;
  starting.value = true;
  errorMsg.value = "";
  try {
    const task = await startSchemeBlindCheckTask({
      document_id: document.value.id,
      name: schemeName(),
      source_kind: props.sourceKind,
      official_scheme_id: props.officialSchemeId ?? null,
      requirement_text: props.requirementText ?? null,
      items: toRequestItems(props.items),
    });
    message.success("检查已发起");
    emit("started", task);
  } catch (err) {
    // 402 余额不足 / 409 已有进行中的检查 / 422 第几项的要求无法识别：文案都来自后端
    errorMsg.value = apiErrorText(err) || "发起检查失败，请稍后重试";
  } finally {
    starting.value = false;
  }
}
</script>

<template>
  <div class="document-upload-start">
    <div v-if="uploading" class="upload-progress">
      <div class="upload-progress-row">
        <span>上传中 {{ uploadPercent }}%</span>
        <span class="upload-bytes">{{ formatBytes(uploadLoaded) }} / {{ formatBytes(uploadTotal) }}</span>
      </div>
      <a-progress :percent="uploadPercent" status="active" :show-info="false" :stroke-width="6" />
    </div>

    <a-upload-dragger
      v-else-if="!document"
      accept=".docx"
      :multiple="false"
      :show-upload-list="false"
      :disabled="disabled || starting"
      :before-upload="handleBeforeUpload"
    >
      <p class="ant-upload-drag-icon">
        <inbox-outlined />
      </p>
      <p class="ant-upload-text">点击或拖拽上传待检的 Word 文档</p>
      <p class="ant-upload-hint">本期只支持 .docx（.doc 请先用 Word 另存为 .docx）；检查范围为整份文档</p>
    </a-upload-dragger>

    <div v-else class="document-info">
      <div class="doc-header">
        <p class="filename">{{ document.original_filename }}</p>
        <span class="doc-status">已上传</span>
      </div>
      <div class="doc-actions">
        <a-button type="link" size="small" :disabled="starting" @click="clearDocument">重新选择</a-button>
      </div>
    </div>

    <a-alert v-if="errorMsg" class="start-error" type="error" show-icon :message="errorMsg" />

    <div class="start-row">
      <a-button
        type="primary"
        :loading="starting"
        :disabled="!!blockedReason || disabled"
        @click="start"
      >
        开始检查
      </a-button>
      <span v-if="billingMode === 'free'" class="billing-tag">本次检查免费</span>
      <span class="start-hint">
        <template v-if="blockedReason">{{ blockedReason }}</template>
        <template v-else>按 {{ enabledCount }} 个启用的检查项检查；{{ billingHint }}</template>
      </span>
    </div>
  </div>
</template>

<style scoped>
.document-upload-start {
  display: flex;
  flex-direction: column;
  gap: 1rem;
}

.upload-progress-row {
  display: flex;
  justify-content: space-between;
  gap: 0.75rem;
  margin-bottom: 0.25rem;
  font-size: 0.85rem;
  color: var(--muted);
}

.upload-bytes {
  font-variant-numeric: tabular-nums;
}

.document-info {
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

.doc-actions {
  margin-top: 0.25rem;
  text-align: right;
}

.start-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.75rem;
}

.start-hint {
  font-size: 0.85rem;
  color: var(--muted);
}

.billing-tag {
  padding: 0.05rem 0.5rem;
  border: 1px solid #b7eb8f;
  border-radius: 999px;
  background: #f6ffed;
  color: #389e0d;
  font-size: 0.8rem;
  white-space: nowrap;
}
</style>
