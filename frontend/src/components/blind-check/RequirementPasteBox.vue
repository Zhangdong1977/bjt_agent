<script setup lang="ts">
/**
 * 暗标检查（方案化流程）· 粘贴要求：把一段暗标编制要求交给 AI 解析成检查项（任务 05）。
 *
 * - 调 POST /api/blind-check/scheme/parse：结果（检查项 + 未解析的原句 + 整体说明）整个抛给父组件，
 *   列表的编辑在 CheckItemEditor；
 * - 解析不扣积分（成本按用量统计），按钮旁写明；
 * - 要求原文通过 v-model 留在父组件：确认发起检查时要随检查项一起提交（requirement_text）。
 *
 * 不接路由；装进页面壳在任务 08。
 */
import { computed, ref } from "vue";
import { message } from "ant-design-vue";
import { parseBlindCheckRequirement, REQUIREMENT_TEXT_MAX_LENGTH } from "@/api/blindCheckScheme";
import type { SchemeParseResponse } from "@/api/blindCheckScheme";
import { apiErrorText } from "@/utils/apiError";

const props = withDefaults(
  defineProps<{
    /** 父组件要求整体不可操作（例如正在发起检查） */
    disabled?: boolean;
  }>(),
  { disabled: false },
);

const emit = defineEmits<{
  /** 解析完成（一条都没识别出也会触发：items 为空、unparsed 列出原句） */
  parsed: [result: SchemeParseResponse];
}>();

/** 要求原文：留在父组件，发起检查时随检查项一起提交 */
const text = defineModel<string>({ default: "" });

const parsing = ref(false);
const errorMsg = ref("");
const summary = ref("");

const charCount = computed(() => text.value.trim().length);
const canParse = computed(() => !props.disabled && !parsing.value && charCount.value > 0);

async function parse() {
  if (!canParse.value) return;
  const requirementText = text.value.trim();
  parsing.value = true;
  errorMsg.value = "";
  summary.value = "";
  try {
    const result = await parseBlindCheckRequirement(requirementText);
    if (result.items.length) {
      summary.value =
        `识别出 ${result.items.length} 个检查项` +
        (result.unparsed.length ? `，${result.unparsed.length} 句未解析` : "") +
        "；请逐项核对后再发起检查";
    } else {
      // 一条都没识别出是正常结果：原句在「未解析」里，由用户决定要不要手动添加
      message.info(result.notes?.[0] || "没有识别出检查项");
    }
    emit("parsed", result);
  } catch (err) {
    // 后端的 detail 是可直接展示的文案（超时 / 使用人数多 / 返回的不是结构化数据）
    errorMsg.value = apiErrorText(err) || "解析失败，请稍后重试";
  } finally {
    parsing.value = false;
  }
}
</script>

<template>
  <div class="requirement-paste-box">
    <a-textarea
      v-model:value="text"
      class="requirement-input"
      :rows="8"
      :maxlength="REQUIREMENT_TEXT_MAX_LENGTH"
      :disabled="disabled || parsing"
      show-count
      placeholder="把招标文件里对暗标（技术标匿名评审）的编制要求粘贴到这里，例如字体字号、行距、页边距、页码、不得出现投标人名称等条款"
    />

    <div class="parse-row">
      <a-button type="primary" :loading="parsing" :disabled="!canParse" @click="parse">
        解析成检查项
      </a-button>
      <span class="parse-hint">由 AI 解析，需要几秒到几十秒；解析不扣积分。识别不出的原句会原样列出</span>
    </div>

    <a-alert v-if="errorMsg" type="error" show-icon :message="errorMsg" />
    <a-alert v-else-if="summary" type="success" show-icon :message="summary" />
  </div>
</template>

<style scoped>
.requirement-paste-box {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
}

.requirement-input {
  font-size: 0.9rem;
}

.parse-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.75rem;
}

.parse-hint {
  font-size: 0.85rem;
  color: var(--muted);
}
</style>
