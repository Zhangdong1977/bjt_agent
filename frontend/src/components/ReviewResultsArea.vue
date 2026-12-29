<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type {
  ActionChecklist,
  ActionChecklistItem,
  ReviewResponse,
  ReviewResult,
  OverallReport,
} from '@/types'
import { renderMarkdown } from '@/utils/markdown'
import { buildCheckItemRows } from '@/utils/reviewChecklist'
import { reviewApi } from '@/api/client'
import BatchConfirmBar from '@/components/feedback/BatchConfirmBar.vue'
import FindingsTable from '@/components/execution/FindingsTable.vue'
import OverallReportPanel from '@/components/OverallReportPanel.vue'
import ActionChecklistPanel from '@/components/ActionChecklistPanel.vue'
import ScoreTablePanel from '@/components/ScoreTablePanel.vue'
// 统计卡片背景图（自带图标）：大类 / 总数 / 风险
import bgCategory from '@/assets/images/ui/result-card-category.png'
import bgTotal from '@/assets/images/ui/result-card-total.png'
import bgRisk from '@/assets/images/ui/result-card-risk.png'

const props = defineProps<{
  reviewResults: ReviewResponse | null | undefined
  todos: any[]
  projectId: string
  taskId: string
  // 可选的自定义报告获取函数：分享页（非项目所有者）传入基于 share token 的
  // fetcher 以绕过 ownership 校验；不传则走默认的 reviewApi.getTodoReport。
  reportFetcher?: (todoId: string) => Promise<string>
  // 只读模式：分享页（非项目所有者查看）时为 true，隐藏"全部确认"等写操作按钮，
  // 这些操作只对项目所有者有意义，对查看者会因权限不足而失败。
  readOnly?: boolean
  // 分享页直接下发总体报告（只读，不轮询不补生成）
  initialOverallReport?: OverallReport | null
}>()

const summary = computed(() => props.reviewResults?.summary ?? {
  category_count: 0,
  check_item_count: 0,
  risk_item_count: 0,
})

const findings = computed<ReviewResult[]>(() => props.reviewResults?.findings ?? [])

const hasFindings = computed(() => findings.value.length > 0)

const selectedKey = ref<string | null>(null)
const reportContent = ref<string>('')
const reportLoading = ref(false)

interface SubAgentGroup {
  key: string
  label: string
  ruleDocName: string
  allFindings: ReviewResult[]
  nonCompliantCount: number
  compliantCount: number
  topSeverity: 'critical' | 'major' | 'minor' | 'none'
  isCompliant: boolean
}

const subAgentGroups = computed<SubAgentGroup[]>(() => {
  const findingsByAgent = new Map<string, ReviewResult[]>()
  for (const f of findings.value) {
    const key = f.rule_doc_name || f.requirement_key
    if (!findingsByAgent.has(key)) {
      findingsByAgent.set(key, [])
    }
    findingsByAgent.get(key)!.push(f)
  }

  const groups: SubAgentGroup[] = []

  for (const todo of props.todos) {
    if (todo.status !== 'completed') continue

    const agentFindings = findingsByAgent.get(todo.rule_doc_name) || []
    const nonCompliant = agentFindings.filter(f => !f.is_compliant)
    const isCompliant = nonCompliant.length === 0

    let topSeverity: 'critical' | 'major' | 'minor' | 'none' = 'none'
    for (const f of nonCompliant) {
      if (f.severity === 'critical') { topSeverity = 'critical'; break }
      if (f.severity === 'major') topSeverity = 'major'
      if (topSeverity === 'none') topSeverity = 'minor'
    }

    groups.push({
      key: todo.id,
      label: (todo.rule_doc_name || '').replace('.md', ''),
      ruleDocName: todo.rule_doc_name,
      allFindings: agentFindings,
      nonCompliantCount: nonCompliant.length,
      compliantCount: agentFindings.filter(f => f.is_compliant).length,
      topSeverity,
      isCompliant,
    })
  }

  // Also include findings not matched to any todo (safety net)
  const matchedKeys = new Set(props.todos.map((t: any) => t.rule_doc_name))
  for (const [key, agentFindings] of findingsByAgent) {
    if (matchedKeys.has(key)) continue
    const nonCompliant = agentFindings.filter(f => !f.is_compliant)
    const isCompliant = nonCompliant.length === 0

    let topSeverity: 'critical' | 'major' | 'minor' | 'none' = 'none'
    for (const f of nonCompliant) {
      if (f.severity === 'critical') { topSeverity = 'critical'; break }
      if (f.severity === 'major') topSeverity = 'major'
      if (topSeverity === 'none') topSeverity = 'minor'
    }

    groups.push({
      key,
      label: key.replace('.md', ''),
      ruleDocName: key,
      allFindings: agentFindings,
      nonCompliantCount: nonCompliant.length,
      compliantCount: agentFindings.filter(f => f.is_compliant).length,
      topSeverity,
      isCompliant,
    })
  }

  // Sort: dictionary order by check item code (A001, A002, ..., B001, C001, ...)
  groups.sort((a, b) => a.label.localeCompare(b.label))

  return groups
})

const selectedGroup = computed<SubAgentGroup | null>(() => {
  if (!selectedKey.value) return null
  return subAgentGroups.value.find(g => g.key === selectedKey.value) ?? null
})

async function selectGroup(key: string) {
  selectedKey.value = key
  reportContent.value = ''
  reportLoading.value = true
  try {
    reportContent.value = props.reportFetcher
      ? await props.reportFetcher(key)
      : await reviewApi.getTodoReport(
          props.projectId,
          props.taskId,
          key,
        )
  } catch {
    reportContent.value = '无法加载报告内容'
  } finally {
    reportLoading.value = false
  }
}

function getSeverityColorClass(severity: string): string {
  switch (severity) {
    case 'critical': return 'sev-critical'
    case 'major': return 'sev-major'
    case 'minor': return 'sev-minor'
    default: return ''
  }
}

// ---- 总体报告：加载 / 轮询 / 补生成 ----
// 时序说明：主流程在 merging_completed 后、任务标记 completed 前生成总体报告，
// 前端此时已跳到结果页——所以 report 为空且任务 running 时轮询等它出现。
const overallReport = ref<OverallReport | null>(props.initialOverallReport ?? null)
const overallGenerating = ref(false)
const overallRegenerating = ref(false)
let overallPollTimer: number | null = null

function stopOverallPolling() {
  if (overallPollTimer !== null) {
    window.clearInterval(overallPollTimer)
    overallPollTimer = null
  }
}

async function fetchOverallReport() {
  if (props.readOnly) return // 分享页数据由 initialOverallReport 提供
  if (!overallReport.value) overallGenerating.value = true
  try {
    const resp = await reviewApi.getOverallReport(props.projectId, props.taskId)
    if (resp.report) {
      overallReport.value = resp.report
      overallGenerating.value = false
      overallRegenerating.value = false
      stopOverallPolling()
      return
    }
    // 任务还在跑（报告生成中）或补生成进行中 → 轮询等待
    if (resp.status === 'running' || overallRegenerating.value) {
      scheduleOverallPolling()
    } else {
      overallGenerating.value = false
    }
  } catch {
    overallGenerating.value = overallReport.value ? false : overallGenerating.value
  }
}

function scheduleOverallPolling() {
  overallGenerating.value = true
  if (overallPollTimer !== null) return
  const deadline = Date.now() + OVERALL_POLL_MS
  overallPollTimer = window.setInterval(async () => {
    if (Date.now() > deadline) {
      stopOverallPolling()
      overallGenerating.value = false
      overallRegenerating.value = false
      return
    }
    await fetchOverallReport()
  }, 4000)
}

async function regenerateOverallReport() {
  if (overallRegenerating.value || props.readOnly) return
  overallRegenerating.value = true
  overallGenerating.value = true
  try {
    await reviewApi.regenerateOverallReport(props.projectId, props.taskId)
    scheduleOverallPolling()
  } catch (err) {
    console.error('生成总体报告失败:', err)
    overallRegenerating.value = false
    overallGenerating.value = false
  }
}

const canRegenerateOverall = computed(
  () =>
    !props.readOnly &&
    !overallReport.value &&
    !overallGenerating.value &&
    !overallRegenerating.value &&
    hasFindings.value,
)

const showOverallPanel = computed(
  () =>
    !!overallReport.value ||
    overallGenerating.value ||
    overallRegenerating.value ||
    canRegenerateOverall.value,
)

// 等待总体报告的轮询上限：汇总层（原子化 + 归组 + 评分表）最坏约 4.5 分钟
const OVERALL_POLL_MS = 6 * 60 * 1000

// ---- 页签：修改清单 / 预估评分表 / 分大类明细 ----
type ResultsTab = 'checklist' | 'score' | 'detail'

const activeTab = ref<ResultsTab>('checklist')
// 清单与评分表互相跳转时要高亮的行键
const highlightKey = ref<string | null>(null)
const scoreHighlightKey = ref<string | null>(null)

// 报告里有（schema_version≥2）用它的；旧任务按 P0 粒度在本地拼（一个不合规明细一行）
const actionChecklist = computed<ActionChecklist | null>(() => {
  const v2 = overallReport.value?.action_checklist
  if (v2 && Array.isArray(v2.items)) return v2
  if (!findings.value.length) return null
  return buildCheckItemRows(findings.value, props.todos)
})

const hasScoreTable = computed(() => !!overallReport.value?.score_table)

// 清单"来源"→ 分大类明细并选中该大类（组键 = todo.id，兜底为 rule_doc_name）
function openSource(item: ActionChecklistItem) {
  const todo = props.todos.find(
    (t: any) => (t.rule_doc_name || '').replace('.md', '') === item.rule_name,
  )
  const fallback = subAgentGroups.value.find(
    (g) => g.label === item.rule_name || g.ruleDocName === item.rule_name,
  )
  const key = todo?.id ?? fallback?.key
  activeTab.value = 'detail'
  highlightKey.value = null
  if (key) selectGroup(key)
}

// 清单"关联评分项" → 评分表并高亮
function openScore(key: string | null) {
  if (!hasScoreTable.value) return
  scoreHighlightKey.value = key
  activeTab.value = 'score'
}

// 评分表"相关清单行" → 清单并高亮
function openChecklist(key: string | null) {
  highlightKey.value = key
  activeTab.value = 'checklist'
}

watch(() => props.taskId, () => {
  stopOverallPolling()
  overallRegenerating.value = false
  overallReport.value = props.initialOverallReport ?? null
  activeTab.value = 'checklist'
  highlightKey.value = null
  scoreHighlightKey.value = null
  fetchOverallReport()
})

onMounted(fetchOverallReport)
onBeforeUnmount(stopOverallPolling)
</script>

<template>
  <div class="review-results-area">
    <!-- 统计区（背景图自带图标，文字叠加在右侧） -->
    <div v-if="hasFindings" class="stats-bar">
      <div class="stat-card" :style="{ backgroundImage: `url(${bgCategory})` }">
        <div class="stat-text">
          <div class="stat-val val-red">{{ summary.category_count }}</div>
          <div class="stat-lbl">检查大类</div>
        </div>
      </div>

      <div class="stat-card" :style="{ backgroundImage: `url(${bgTotal})` }">
        <div class="stat-text">
          <div class="stat-val val-blue">{{ summary.check_item_count }}</div>
          <div class="stat-lbl">检查项总数</div>
        </div>
      </div>

      <div class="stat-card" :style="{ backgroundImage: `url(${bgRisk})` }">
        <div class="stat-text">
          <div class="stat-val val-amber">{{ summary.risk_item_count }}</div>
          <div class="stat-lbl">风险项总数</div>
        </div>
      </div>
    </div>

    <!-- 总体报告（报告生成 Agent 汇总层） -->
    <OverallReportPanel
      v-if="showOverallPanel"
      :report="overallReport"
      :generating="overallGenerating || overallRegenerating"
      :can-regenerate="canRegenerateOverall"
      :regenerating="overallRegenerating"
      @regenerate="regenerateOverallReport"
      @open-checklist="openChecklist"
    />

    <!-- 页签：修改清单（默认）/ 预估评分表 / 分大类明细 -->
    <div v-if="hasFindings" class="results-tabs">
      <div class="tab-bar" role="tablist">
        <button
          class="tab-btn"
          :class="{ active: activeTab === 'checklist' }"
          role="tab"
          :aria-selected="activeTab === 'checklist'"
          @click="activeTab = 'checklist'"
        >
          修改清单
          <span class="tab-count">{{ actionChecklist?.stats.total ?? 0 }}</span>
        </button>
        <button
          v-if="overallReport?.score_table"
          class="tab-btn"
          :class="{ active: activeTab === 'score' }"
          role="tab"
          :aria-selected="activeTab === 'score'"
          @click="activeTab = 'score'"
        >
          预估评分表
        </button>
        <button
          class="tab-btn"
          :class="{ active: activeTab === 'detail' }"
          role="tab"
          :aria-selected="activeTab === 'detail'"
          @click="activeTab = 'detail'"
        >
          分大类明细
        </button>
      </div>

      <ActionChecklistPanel
        v-if="actionChecklist"
        v-show="activeTab === 'checklist'"
        :checklist="actionChecklist"
        :highlight-key="highlightKey"
        @open-source="openSource"
        @open-score="openScore"
      />

      <ScoreTablePanel
        v-if="overallReport?.score_table"
        v-show="activeTab === 'score'"
        :table="overallReport.score_table"
        :highlight-key="scoreHighlightKey"
        @open-checklist="openChecklist"
      />

      <!-- 分大类明细：左右分栏 -->
        <div v-show="activeTab === 'detail'" class="split-panel">
        <!-- 左面板：检查项清单 -->
        <div class="left-panel">
          <div class="panel-header">
            <span>检查项清单</span>
            <span class="count-badge">{{ subAgentGroups.length }}</span>
          </div>
          <div class="group-list">
            <div
              v-for="group in subAgentGroups"
              :key="group.key"
              :class="['group-item', { selected: selectedKey === group.key }]"
              @click="selectGroup(group.key)"
            >
              <div class="group-item-left">
                <span :class="['severity-dot', getSeverityColorClass(group.topSeverity)]"></span>
                <span class="group-label">{{ group.label }}</span>
              </div>
              <div class="group-item-right">
                <span v-if="group.isCompliant" class="group-count pass">✓</span>
                <span v-else class="group-count risk">!</span>
              </div>
            </div>
          </div>
        </div>

        <!-- 右面板：报告内容 -->
        <div class="right-panel">
          <template v-if="selectedGroup">
            <div class="detail-header">
              <h3 class="detail-title">{{ selectedGroup.label }}</h3>
              <div class="detail-stats">
                <span :class="['status-tag', selectedGroup.isCompliant ? 'compliant' : 'risk']">
                  {{ selectedGroup.isCompliant ? '全部合规' : `风险项 ${selectedGroup.nonCompliantCount}` }}
                </span>
                <BatchConfirmBar
                  v-if="!selectedGroup.isCompliant && !readOnly"
                  :project-id="projectId"
                  :task-id="taskId"
                  :rule-doc-name="selectedGroup.ruleDocName"
                  :finding-count="selectedGroup.nonCompliantCount"
                  @batch-confirmed="() => {}"
                />
              </div>
            </div>
            <div class="report-content">
              <div v-if="reportLoading" class="report-loading">加载中...</div>
              <div v-else class="markdown-body" v-html="renderMarkdown(reportContent)"></div>
              <!-- Findings detail table with feedback -->
              <FindingsTable
                v-if="selectedGroup.allFindings.length > 0"
                :findings="selectedGroup.allFindings"
                :project-id="projectId"
                :read-only="readOnly"
              />
            </div>
          </template>
          <div v-else class="detail-placeholder">
            ← 选择左侧检查项查看报告
          </div>
        </div>
      </div>
      </div>

    <!-- 空状态 -->
    <div v-if="!hasFindings" class="no-results">
      <p>暂无审查结果</p>
    </div>
  </div>
</template>

<style scoped>
.review-results-area {
  padding: 1rem;
}

/* 统计区（背景图自带图标，数字与标签叠加在右侧） */
.stats-bar {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 14px;
  margin-bottom: 18px;
}

.stat-card {
  position: relative;
  height: 90px;
  /* 卡片宽度由"高度 × 背景图宽高比"推导（约 308px），等于图的渲染宽度；
     配合 justify-self:center，让卡片在 1fr 网格单元内居中而不再被横向拉伸。
     这样数字与标签始终叠加在背景图右侧的文本区上，宽屏下不再漂移到图外。 */
  aspect-ratio: 322 / 94;
  justify-self: center;
  max-width: 100%;
  background-size: 100% 100%;
  background-position: center;
  background-repeat: no-repeat;
  border-radius: 10px;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 0 22px;
  overflow: hidden;
}

.stat-text {
  text-align: center;
  min-width: 0;
}

.stat-val {
  font-size: 28px;
  font-weight: 700;
  line-height: 1;
  letter-spacing: -0.02em;
}

.val-red { color: #D7041A; }
.val-blue { color: #2090F0; }
.val-amber { color: #FA8C16; }

.stat-lbl {
  font-size: 12px;
  color: #888;
  margin-top: 6px;
  letter-spacing: 0.02em;
}

/* 页签容器 */
.tab-bar {
  display: flex;
  gap: 4px;
  border-bottom: 1px solid var(--line);
  margin-bottom: 12px;
}

.tab-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 14px;
  color: var(--sub, #666);
  background: none;
  border: none;
  border-bottom: 2px solid transparent;
  padding: 8px 14px;
  margin-bottom: -1px;
  cursor: pointer;
  transition: color 0.12s;
}

.tab-btn:hover {
  color: var(--text);
}

.tab-btn.active {
  color: var(--red);
  font-weight: 600;
  border-bottom-color: var(--red);
}

.tab-count {
  font-size: 11px;
  line-height: 1;
  padding: 3px 7px;
  border-radius: 10px;
  background: var(--red-dim);
  color: var(--red);
}

/* 左右分栏 */
.split-panel {
  display: grid;
  grid-template-columns: 280px 1fr;
  gap: 1px;
  background: var(--line);
  border: 1px solid var(--line);
  border-radius: var(--r);
  overflow: hidden;
}

.left-panel,
.right-panel {
  background: var(--bg1);
}

/* 左面板 */
.panel-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 12px 14px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text);
  border-bottom: 1px solid var(--line);
}

.count-badge {
  background: var(--red-dim);
  color: var(--red);
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 10px;
  font-weight: 500;
}

.group-list {
  overflow-y: auto;
  max-height: 500px;
}

.group-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 14px;
  cursor: pointer;
  border-bottom: 1px solid var(--line);
  transition: background 0.12s;
}

.group-item:hover {
  background: var(--bg2);
}

.group-item.selected {
  background: var(--blue-bg);
  border-left: 3px solid var(--blue-dim);
}

.group-item-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.severity-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
}

.severity-dot.sev-critical { background: var(--red); }
.severity-dot.sev-major { background: var(--amber); }
.severity-dot.sev-minor { background: var(--amber); }

.group-label {
  font-size: 13px;
  color: var(--text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.group-item-right {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
  margin-left: 8px;
}

.group-count {
  font-size: 12px;
  font-weight: 500;
}

.group-count.risk { color: var(--red); }
.group-count.pass { color: var(--green); }

/* 右面板 */
.right-panel {
  overflow-y: auto;
  max-height: 600px;
}

.detail-header {
  padding: 12px 16px;
  border-bottom: 1px solid var(--line);
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.detail-title {
  font-size: 16px;
  font-weight: 600;
  color: var(--text);
  margin: 0;
}

.detail-stats {
  display: flex;
  gap: 12px;
}

.status-tag {
  padding: 2px 8px;
  border-radius: 4px;
  font-size: 11px;
  font-weight: 500;
}

.status-tag.compliant { background: var(--green-dim, #d4edda); color: var(--green); }
.status-tag.risk { background: var(--red-dim); color: var(--red); }

/* 报告内容区域 */
.report-content {
  padding: 16px;
}

.report-loading {
  text-align: center;
  color: var(--muted);
  padding: 2rem;
}

.markdown-body {
  line-height: 1.7;
  word-break: break-word;
  color: var(--text);
}

.markdown-body :deep(h1) {
  font-size: 20px;
  font-weight: 700;
  margin: 0 0 12px;
  padding-bottom: 8px;
  border-bottom: 2px solid var(--line);
}

.markdown-body :deep(h2) {
  font-size: 17px;
  font-weight: 600;
  margin: 16px 0 8px;
  padding-bottom: 4px;
  border-bottom: 1px solid var(--line);
}

.markdown-body :deep(h3) {
  font-size: 15px;
  font-weight: 600;
  margin: 12px 0 6px;
}

.markdown-body :deep(p) {
  margin: 6px 0;
  font-size: 14px;
}

.markdown-body :deep(ul),
.markdown-body :deep(ol) {
  padding-left: 1.5em;
  margin: 6px 0;
}

.markdown-body :deep(li) {
  margin: 3px 0;
  font-size: 14px;
}

.markdown-body :deep(strong) {
  font-weight: 600;
}

.markdown-body :deep(table) {
  width: 100%;
  border-collapse: collapse;
  margin: 8px 0;
  font-size: 13px;
}

.markdown-body :deep(th),
.markdown-body :deep(td) {
  border: 1px solid var(--line);
  padding: 6px 10px;
  text-align: left;
}

.markdown-body :deep(th) {
  background: var(--bg2);
  font-weight: 600;
}

.markdown-body :deep(code) {
  background: var(--bg2);
  padding: 1px 4px;
  border-radius: 3px;
  font-size: 13px;
}

.markdown-body :deep(hr) {
  border: none;
  border-top: 1px solid var(--line);
  margin: 12px 0;
}

.markdown-body :deep(blockquote) {
  border-left: 3px solid var(--blue-dim);
  padding-left: 12px;
  margin: 8px 0;
  color: var(--sub);
}

/* 占位 */
.detail-placeholder {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 100%;
  min-height: 200px;
  color: var(--muted);
  font-size: 14px;
}

/* 空状态 */
.no-results {
  text-align: center;
  padding: 2rem;
  color: var(--sub);
}

@media (max-width: 767px) {
  .stats-bar {
    grid-template-columns: 1fr;
    gap: 10px;
  }

  .split-panel {
    grid-template-columns: 1fr;
  }
}
</style>
