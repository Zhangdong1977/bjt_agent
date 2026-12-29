<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import { reviewApi } from '@/api/client'
import { useBillingStore } from '@/stores/billing'
import type { RuleDocInfo } from '@/types'

const props = defineProps<{
  open: boolean
}>()

const emit = defineEmits<{
  (e: 'update:open', value: boolean): void
  (e: 'confirm', selectedRuleDocs: string[]): void
}>()

const billingStore = useBillingStore()
/** 图片解析成本提示按形态切词：公有云扣积分，私有云扣企业 OCR 次数池 */
const imageCostTitle = computed(() =>
  billingStore.privateCloud ? '图片解析会消耗 OCR 次数' : '图片解析会消耗积分',
)
const imageCostDesc = computed(() =>
  billingStore.privateCloud
    ? '检查过程中会对文档中的图片进行解析，每张图片消耗 1 次 OCR 识别次数。如果文档中技术部分图片较多，请酌情考虑'
    : '检查过程中会对文档中的图片进行解析，并消耗对应的积分。如果文档中技术部分图片较多，请酌情考虑',
)

const loading = ref(false)
const errorMsg = ref('')
const ruleDocs = ref<RuleDocInfo[]>([])
const checked = ref<string[]>([])

const allNames = computed(() => ruleDocs.value.map((d) => d.name))
const defaultNames = computed(() =>
  ruleDocs.value.filter((d) => d.default_selected).map((d) => d.name),
)
const allChecked = computed(
  () => ruleDocs.value.length > 0 && checked.value.length === ruleDocs.value.length,
)
const indeterminate = computed(() => checked.value.length > 0 && !allChecked.value)

async function loadRuleDocs() {
  loading.value = true
  errorMsg.value = ''
  try {
    ruleDocs.value = await reviewApi.getRuleDocs()
    checked.value = defaultNames.value
  } catch (e: any) {
    errorMsg.value = e?.response?.data?.detail || '加载检查项列表失败，请稍后重试'
  } finally {
    loading.value = false
  }
}

// 每次打开都重新拉取列表并恢复默认勾选，规则库可能在上次打开后有变化
watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      loadRuleDocs()
    } else {
      ruleDocs.value = []
      checked.value = []
      errorMsg.value = ''
    }
  },
)

function toggleAll() {
  checked.value = allChecked.value ? [] : allNames.value
}

function resetDefaults() {
  checked.value = defaultNames.value
}

function handleConfirm() {
  if (loading.value || errorMsg.value) return
  if (checked.value.length === 0) {
    message.warning('请至少选择一个检查项大类')
    return
  }
  emit('confirm', [...checked.value])
  emit('update:open', false)
}

function handleClose() {
  emit('update:open', false)
}
</script>

<template>
  <a-modal
    :open="open"
    title="选择检查项"
    width="660px"
    :destroy-on-close="true"
    @cancel="handleClose"
  >
    <a-spin :spinning="loading">
      <div v-if="errorMsg" class="rule-error">
        <a-alert type="error" show-icon :message="errorMsg" />
        <a-button class="rule-retry" @click="loadRuleDocs">重试</a-button>
      </div>

      <div v-else>
        <!-- 图片解析成本提示：预识别按任务把项目内全部图片逐张识别，图片越多成本越高（文案按形态切词） -->
        <a-alert class="rule-cost-tip" type="warning" show-icon :message="imageCostTitle">
          <template #description>
            {{ imageCostDesc }}<strong>只对商务部分进行检查</strong>，将大大节约检查成本。
          </template>
        </a-alert>

        <p class="rule-tip">
          请选择本次需要检查的项目大类，未勾选的大类将不进行检查（默认不检查签字盖章）。
          <span class="rule-count">已选 {{ checked.length }} / {{ ruleDocs.length }} 项</span>
        </p>

        <div class="rule-toolbar">
          <a-checkbox
            :checked="allChecked"
            :indeterminate="indeterminate"
            @change="toggleAll"
          >
            全选
          </a-checkbox>
          <a-button type="link" size="small" class="rule-reset" @click="resetDefaults">
            恢复默认
          </a-button>
        </div>

        <a-checkbox-group v-model:value="checked" class="rule-group">
          <a-checkbox v-for="doc in ruleDocs" :key="doc.name" :value="doc.name" class="rule-item">
            {{ doc.stem }}
          </a-checkbox>
        </a-checkbox-group>
      </div>
    </a-spin>

    <template #footer>
      <a-button @click="handleClose">取消</a-button>
      <a-button
        type="primary"
        :disabled="!!errorMsg || checked.length === 0"
        @click="handleConfirm"
      >
        开始检查
      </a-button>
    </template>
  </a-modal>
</template>

<style scoped>
/* 提示条比默认收窄一档（默认上下内边距 20px）：弹窗固定距顶 100px，
   20 个大类的勾选列表 + 提示条要在 720 高的屏幕上放得下 */
.rule-cost-tip {
  margin-bottom: 12px;
  padding: 10px 16px;
}

.rule-cost-tip :deep(.ant-alert-message) {
  margin-bottom: 4px;
}

.rule-tip {
  margin: 0 0 8px;
  color: var(--sub, #888);
  font-size: 13px;
  line-height: 1.6;
}

.rule-count {
  margin-left: 8px;
  color: var(--sub, #999);
  white-space: nowrap;
}

.rule-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 6px 0;
  margin-bottom: 4px;
  border-bottom: 1px solid var(--line, #eee);
}

.rule-reset {
  padding: 0;
}

.rule-group {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 4px 16px;
  max-height: 320px;
  overflow-y: auto;
  padding: 8px 0 0;
}

/* 大类名较长（如 "A002 检查投标文件结构与招标文件提供的模板一致性"），允许换行 */
.rule-item {
  align-items: flex-start;
  margin-right: 0;
  white-space: normal;
  line-height: 1.5;
}

.rule-item :deep(span) {
  font-size: 13px;
}

.rule-error {
  padding: 12px 0;
  text-align: center;
}

.rule-retry {
  margin-top: 12px;
}
</style>
