<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type {
  ChecklistHintKind,
  ChecklistSeverity,
  OverallHint,
  OverallReport,
  OverallRiskSectionEntry,
  RequirementCoverageItem,
  ReviewScopeRule,
} from '@/types'

// 总体报告面板：评级徽标 + 风险等级分布 + 严重/重要/一般三节 + 要求覆盖对照表 + 补充提示 + 评分项摘要。
// 纯展示组件；数据加载/补生成/轮询逻辑由父组件（ReviewResultsArea）负责。
const props = defineProps<{
  report: OverallReport | null
  // generating = 检查已完成但报告还在生成（任务 running 或补生成进行中）
  generating: boolean
  canRegenerate: boolean
  regenerating: boolean
}>()

const emit = defineEmits<{
  (e: 'regenerate'): void
  // 要求覆盖对照表 / 补充提示 → 修改清单并高亮对应行
  (e: 'open-checklist', key: string): void
}>()

// 严重红/重要橙/一般绿（与 PDF 导出配色一致）
const SEV_META: Record<
  'critical' | 'major' | 'minor',
  { title: string; color: string; bg: string }
> = {
  critical: { title: '严重风险', color: '#f5222d', bg: '#fff1f0' },
  major: { title: '重要风险', color: '#fa8c16', bg: '#fff7e6' },
  minor: { title: '一般风险', color: '#52c41a', bg: '#f6ffed' },
}

const SEV_LABEL: Record<ChecklistSeverity, string> = { critical: '严重', major: '重要', minor: '一般' }

const LEVEL_META: Record<string, { color: string; bg: string }> = {
  高: { color: '#f5222d', bg: '#fff1f0' },
  中: { color: '#fa8c16', bg: '#fff7e6' },
  低: { color: '#52c41a', bg: '#f6ffed' },
}

const SECTIONS: Array<'critical' | 'major' | 'minor'> = ['critical', 'major', 'minor']

function sectionEntries(sev: 'critical' | 'major' | 'minor'): OverallRiskSectionEntry[] {
  return props.report?.risk_sections?.[sev] ?? []
}

function fmtScore(v: number | null | undefined): string {
  if (v === null || v === undefined) return '—'
  return Number.isInteger(v) ? String(v) : String(v)
}

function tone(color: string, bg: string): { color: string; background: string } {
  return { color, background: bg }
}

// ---- 检查范围：没勾选的规则这次没有人看 ----
const unselectedRules = computed<ReviewScopeRule[]>(() => props.report?.scope?.unselected_rules ?? [])
const selectedRuleCount = computed(() => props.report?.scope?.selected_rules?.length ?? 0)

// ---- 要求覆盖对照表：招标文件评标办法里的评审因素逐条对到修改清单 ----
type CoverageFilter = 'all' | 'issue' | 'ok' | 'unchecked'
const COVERAGE_COLLAPSED = 8
const coverageFilter = ref<CoverageFilter>('all')
const coverageOpen = ref(false)
const coverageExpanded = ref(false)

const coverage = computed(() => props.report?.requirement_coverage ?? null)
const coverageItems = computed<RequirementCoverageItem[]>(() => coverage.value?.items ?? [])
const coverageRows = computed(() => {
  const f = coverageFilter.value
  return f === 'all' ? coverageItems.value : coverageItems.value.filter((it) => it.status === f)
})
const coverageVisible = computed(() =>
  coverageExpanded.value ? coverageRows.value : coverageRows.value.slice(0, COVERAGE_COLLAPSED),
)
const coverageHiddenCount = computed(() => coverageRows.value.length - coverageVisible.value.length)

const uncheckedNote = computed(() => {
  const s = coverage.value?.summary
  if (!s?.unchecked) return ''
  const parts: string[] = []
  if (s.unselected) parts.push(`规则未勾选 ${s.unselected}`)
  if (s.no_rule) parts.push(`没有对应的检查规则 ${s.no_rule}`)
  if (s.failed) parts.push(`规则未查成 ${s.failed}`)
  return `未检查 ${s.unchecked} 条` + (parts.length ? `：${parts.join('、')}` : '')
})

function pickCoverageFilter(f: CoverageFilter) {
  coverageFilter.value = coverageFilter.value === f ? 'all' : f
  coverageOpen.value = true
}

// 与后端 review_coverage.status_label 同一套说法
const UNCHECKED_LABELS: Record<string, string> = {
  unselected: '未检查：规则未勾选',
  no_rule: '无对应检查规则',
  failed: '未检查：规则未查成',
  unfinished: '未检查：规则未查完',
}

function coverageLabel(item: RequirementCoverageItem): string {
  if (item.status === 'issue') {
    const sev = item.max_severity ? SEV_LABEL[item.max_severity] : ''
    return `有问题 ${item.issue_count} 条` + (sev ? `（最高 ${sev}）` : '')
  }
  if (item.status === 'ok') return item.basis === 'row' ? '已核对，未报问题' : '规则已查，未报问题'
  return UNCHECKED_LABELS[item.reason ?? ''] ?? '未检查'
}

function coverageTone(item: RequirementCoverageItem): { color: string; background: string } {
  if (item.status === 'issue') {
    const m = SEV_META[item.max_severity ?? 'major']
    return tone(m.color, m.bg)
  }
  if (item.status === 'ok') return tone('#389e0d', '#f6ffed')
  return tone('#8c8c8c', '#fafafa')
}

function ruleUnselected(item: RequirementCoverageItem, code: string): boolean {
  return item.unselected?.includes(code) ?? false
}

function openCoverageRow(item: RequirementCoverageItem) {
  const key = item.row_keys?.[0]
  if (key) emit('open-checklist', key)
}

// ---- 补充提示：其他观察 / 预检提示（不是查出来的问题） ----
const HINT_COLLAPSED = 5
const hintsExpanded = ref(false)
const hints = computed<OverallHint[]>(() => props.report?.hints ?? [])
const visibleHints = computed(() =>
  hintsExpanded.value ? hints.value : hints.value.slice(0, HINT_COLLAPSED),
)
const hintCounts = computed(() => {
  let observation = 0
  let precheck = 0
  for (const h of hints.value) {
    if (h.kind === 'precheck') precheck += 1
    else observation += 1
  }
  return { observation, precheck }
})

function hintKindLabel(kind: ChecklistHintKind): string {
  return kind === 'precheck' ? '预检提示' : '其他观察'
}

// 换了一份报告（切换任务 / 补生成）：展开与筛选回到初始状态
watch(
  () => props.report?.generated_at,
  () => {
    coverageFilter.value = 'all'
    coverageOpen.value = false
    coverageExpanded.value = false
    hintsExpanded.value = false
  },
)
</script>

<template>
  <div class="overall-panel">
    <!-- 有报告：正常渲染 -->
    <template v-if="report">
      <div class="panel-head">
        <span class="panel-title">总体报告</span>
        <span
          v-if="report.degraded"
          class="degraded-tag"
          title="精简描述生成失败，已降级为原始结论摘录"
        >降级版</span>
      </div>

      <!-- 评级 + 分布 -->
      <div class="overview-row">
        <div
          class="level-badge"
          :style="{
            color: LEVEL_META[report.rejection_risk?.level]?.color || '#222',
            background: LEVEL_META[report.rejection_risk?.level]?.bg || '#f5f5f5',
          }"
        >
          废标风险评级：{{ report.rejection_risk?.level ?? '—' }}
        </div>
        <div class="dist-chips">
          <span
            v-for="(meta, sev) in SEV_META"
            :key="sev"
            class="dist-chip"
            :style="{ color: meta.color, background: meta.bg }"
          >
            {{ meta.title.replace('风险', '') }} {{ report.summary?.severity_dist?.[sev] ?? 0 }} 项
          </span>
        </div>
      </div>
      <p v-if="report.rejection_risk?.reason" class="level-reason">
        {{ report.rejection_risk.reason }}
      </p>
      <p v-if="report.summary?.failed_categories?.length" class="failed-note">
        以下大类子检查未成功，结果可能不完整：{{ report.summary.failed_categories.join('、') }}
      </p>
      <p v-if="unselectedRules.length" class="failed-note">
        检查范围：本次勾选 {{ selectedRuleCount }} 条规则，未勾选 {{ unselectedRules.length }}
        条——{{ unselectedRules.map((r) => r.name || r.code).join('、') }}；这些方面的问题不在本次检查范围内。
      </p>

      <!-- 三节风险 -->
      <div v-for="sev in SECTIONS" :key="sev" class="risk-section">
        <div class="section-title" :style="{ color: SEV_META[sev].color }">
          <span class="section-bar" :style="{ background: SEV_META[sev].color }"></span>
          {{ SEV_META[sev].title }}
        </div>
        <template v-if="sectionEntries(sev).length">
          <div
            v-for="entry in sectionEntries(sev)"
            :key="entry.rule_doc_code + entry.rule_doc"
            class="risk-entry"
            :style="{ borderLeftColor: SEV_META[sev].color, background: SEV_META[sev].bg }"
          >
            <div class="entry-head">
              <span class="entry-doc" :style="{ color: SEV_META[sev].color }">
                {{ entry.rule_doc }}
              </span>
              <span class="entry-count">{{ entry.action_count ?? entry.count }} 项</span>
              <span
                v-if="sev === 'critical' && entry.rejection_related"
                class="rejection-tag"
              >涉及废标条款</span>
            </div>
            <p class="entry-summary">{{ entry.summary }}</p>
          </div>
        </template>
        <div v-else class="section-empty">无</div>
      </div>

      <!-- 要求覆盖对照表：默认只给汇总，点开看逐条 -->
      <div v-if="coverage && coverageItems.length" class="risk-section">
        <div class="section-title section-neutral">
          <span class="section-bar bar-neutral"></span>
          要求覆盖对照表
          <span class="section-sub">对照{{ coverage.source }}，共 {{ coverage.summary.total }} 条评审因素</span>
          <button class="section-toggle" @click="coverageOpen = !coverageOpen">
            {{ coverageOpen ? '收起' : '展开' }}
          </button>
        </div>
        <div class="cov-filters">
          <button
            :class="['cov-chip', { active: coverageFilter === 'issue' }]"
            :style="coverageFilter === 'issue' ? tone(SEV_META.major.color, SEV_META.major.bg) : undefined"
            @click="pickCoverageFilter('issue')"
          >有问题 {{ coverage.summary.issue }}</button>
          <button
            :class="['cov-chip', { active: coverageFilter === 'ok' }]"
            :style="coverageFilter === 'ok' ? tone('#389e0d', '#f6ffed') : undefined"
            @click="pickCoverageFilter('ok')"
          >未报问题 {{ coverage.summary.ok }}</button>
          <button
            :class="['cov-chip', { active: coverageFilter === 'unchecked' }]"
            :style="coverageFilter === 'unchecked' ? tone('#8c8c8c', '#fafafa') : undefined"
            :title="uncheckedNote"
            @click="pickCoverageFilter('unchecked')"
          >未检查 {{ coverage.summary.unchecked }}</button>
        </div>
        <p v-if="uncheckedNote" class="cov-note">{{ uncheckedNote }}</p>

        <template v-if="coverageOpen">
          <table class="score-table cov-table">
            <thead>
              <tr>
                <th class="cov-c-no">条款号</th>
                <th class="cov-c-factor">评审因素</th>
                <th>评审标准</th>
                <th class="cov-c-rules">负责规则</th>
                <th class="cov-c-status">核对情况</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="(item, i) in coverageVisible"
                :key="`${item.no}-${i}`"
                :class="{ 'cov-row-link': item.row_keys?.length }"
                @click="openCoverageRow(item)"
              >
                <td class="cov-no">{{ item.no || '—' }}</td>
                <td>
                  <div>{{ item.factor }}</div>
                  <div v-if="item.stage" class="cov-stage">{{ item.stage }}</div>
                </td>
                <td class="cov-standard" :title="item.standard">{{ item.standard || '—' }}</td>
                <td class="cov-rules">
                  <template v-if="item.rules?.length">
                    <span
                      v-for="code in item.rules"
                      :key="code"
                      :class="['cov-rule', { dim: ruleUnselected(item, code) }]"
                      :title="ruleUnselected(item, code) ? `${code}（本次未勾选）` : undefined"
                    >{{ code }}</span>
                  </template>
                  <span v-else class="cov-none">无</span>
                </td>
                <td>
                  <span class="cov-status" :style="coverageTone(item)">{{ coverageLabel(item) }}</span>
                  <div v-if="item.status === 'issue'" class="cov-stage">点此查看问题行</div>
                </td>
              </tr>
            </tbody>
          </table>
          <button v-if="coverageHiddenCount > 0" class="cov-more" @click="coverageExpanded = true">
            展开其余 {{ coverageHiddenCount }} 条
          </button>
          <button
            v-else-if="coverageExpanded && coverageRows.length > COVERAGE_COLLAPSED"
            class="cov-more"
            @click="coverageExpanded = false"
          >收起</button>
          <p class="cov-note">{{ coverage.note }}</p>
        </template>
      </div>

      <!-- 补充提示：其他观察 / 预检提示，不是查出来的问题 -->
      <div v-if="hints.length" class="risk-section">
        <div class="section-title section-neutral">
          <span class="section-bar bar-hint"></span>
          补充提示
          <span class="section-sub">
            其他观察 {{ hintCounts.observation }} · 预检提示 {{ hintCounts.precheck }}；不是查出来的问题，请对照原件确认
          </span>
        </div>
        <div
          v-for="h in visibleHints"
          :key="h.key"
          class="hint-entry"
          :title="h.problem"
          @click="emit('open-checklist', h.key)"
        >
          <span class="hint-kind" :class="h.kind">{{ hintKindLabel(h.kind) }}</span>
          <span class="hint-sev" :style="tone(SEV_META[h.severity]?.color ?? '#666', SEV_META[h.severity]?.bg ?? '#f5f5f5')">
            {{ SEV_LABEL[h.severity] ?? h.severity }}
          </span>
          <span class="hint-rule">{{ h.rule_code }}</span>
          <span class="hint-text">{{ h.title || h.problem }}</span>
          <span v-if="h.needs_confirmation" class="hint-flag">待确认</span>
        </div>
        <button v-if="hints.length > visibleHints.length" class="cov-more" @click="hintsExpanded = true">
          展开其余 {{ hints.length - visibleHints.length }} 条
        </button>
      </div>

      <!-- 评分项得分摘要：schema_version≥2 由"预估评分表"页签取代，只给旧任务显示 -->
      <div v-if="report.score_items?.length && !report.score_table" class="risk-section">
        <div class="section-title section-score">
          <span class="section-bar bar-score"></span>
          评分项得分摘要
        </div>
        <table class="score-table">
          <thead>
            <tr>
              <th>评分项</th>
              <th>满分</th>
              <th>预估得分</th>
              <th>说明</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in report.score_items" :key="item.code + item.name">
              <td>{{ item.name }}</td>
              <td class="num">{{ fmtScore(item.full_score) }}</td>
              <td class="num">{{ fmtScore(item.estimated_score) }}</td>
              <td>{{ item.note || '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>

    <!-- 报告生成中 -->
    <div v-else-if="generating" class="pending-box">
      <span class="spin"></span>
      检查已完成，正在汇总修改清单、评分表与总体报告…
    </div>

    <!-- 无报告且可补生成（历史任务） -->
    <div v-else-if="canRegenerate" class="pending-box">
      <span>本任务尚未生成总体报告</span>
      <button class="gen-btn" :disabled="regenerating" @click="emit('regenerate')">
        {{ regenerating ? '生成中…' : '生成总体报告' }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.overall-panel {
  border: 1px solid var(--line);
  border-radius: var(--r);
  background: var(--bg1);
  padding: 16px;
  margin-bottom: 18px;
}

.panel-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 12px;
}

.panel-title {
  font-size: 16px;
  font-weight: 700;
  color: var(--text);
}

.degraded-tag {
  font-size: 11px;
  color: var(--muted);
  border: 1px solid var(--line);
  border-radius: 4px;
  padding: 1px 6px;
}

.overview-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}

.level-badge {
  font-size: 14px;
  font-weight: 700;
  padding: 4px 12px;
  border-radius: 6px;
}

.dist-chips {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.dist-chip {
  font-size: 12px;
  font-weight: 600;
  padding: 3px 10px;
  border-radius: 12px;
}

.level-reason {
  margin: 10px 0 0;
  font-size: 13px;
  color: var(--sub, #666);
  line-height: 1.6;
}

.failed-note {
  margin: 6px 0 0;
  font-size: 12px;
  color: var(--muted);
}

.risk-section {
  margin-top: 16px;
}

.section-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  font-weight: 700;
  margin-bottom: 8px;
}

.section-bar {
  width: 4px;
  height: 14px;
  border-radius: 2px;
  flex-shrink: 0;
}

.section-neutral {
  color: var(--text);
  flex-wrap: wrap;
}

.section-sub {
  font-size: 12px;
  font-weight: 400;
  color: var(--muted);
}

.section-toggle {
  margin-left: auto;
  font-size: 12px;
  color: var(--blue-dim, #2090f0);
  background: none;
  border: none;
  padding: 0;
  cursor: pointer;
}

.section-score {
  color: var(--text);
}

.bar-score {
  background: var(--blue-dim, #2090f0);
}

.bar-neutral {
  background: #8c8c8c;
}

.bar-hint {
  background: #13c2c2;
}

.risk-entry {
  border-left: 3px solid;
  border-radius: 6px;
  padding: 8px 12px;
  margin-bottom: 8px;
}

.entry-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.entry-doc {
  font-size: 13px;
  font-weight: 700;
}

.entry-count {
  font-size: 12px;
  color: var(--muted);
}

.rejection-tag {
  font-size: 11px;
  font-weight: 600;
  color: #f5222d;
  border: 1px solid #f5222d;
  border-radius: 4px;
  padding: 0 6px;
}

.entry-summary {
  margin: 4px 0 0;
  font-size: 13px;
  color: var(--text);
  line-height: 1.7;
}

.section-empty {
  font-size: 13px;
  color: var(--muted);
  padding: 2px 0 0 12px;
}

.score-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.score-table th,
.score-table td {
  border: 1px solid var(--line);
  padding: 6px 10px;
  text-align: left;
  vertical-align: top;
}

.score-table th {
  background: var(--bg2);
  font-weight: 600;
}

.score-table td.num {
  text-align: center;
  white-space: nowrap;
}

/* ---- 要求覆盖对照表 ---- */
.cov-filters {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.cov-chip {
  font-size: 12px;
  font-weight: 600;
  padding: 3px 10px;
  border-radius: 12px;
  border: 1px solid var(--line);
  background: var(--bg2);
  color: var(--sub, #666);
  cursor: pointer;
}

.cov-chip.active {
  box-shadow: 0 0 0 2px currentColor;
}

.cov-note {
  margin: 6px 0 0;
  font-size: 12px;
  color: var(--muted);
  line-height: 1.6;
}

/* 固定列宽布局：评审标准里一行不换行的长句不能把表撑出容器（同 ActionChecklistPanel 的老坑） */
.cov-table {
  margin-top: 8px;
  table-layout: fixed;
}

.cov-c-no {
  width: 68px;
}

.cov-c-factor {
  width: 21%;
}

.cov-c-rules {
  width: 150px;
}

.cov-c-status {
  width: 168px;
}

.cov-no {
  color: var(--sub, #666);
  white-space: nowrap;
}

.cov-stage {
  font-size: 12px;
  color: var(--muted);
  margin-top: 2px;
}

.cov-standard {
  color: var(--sub, #666);
  word-break: break-word;
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 3;
  overflow: hidden;
}

.cov-rules {
  word-break: break-word;
}

.cov-rule {
  display: inline-block;
  font-size: 12px;
  font-weight: 600;
  color: var(--blue-dim, #2090f0);
  background: var(--blue-bg, #e6f4ff);
  border-radius: 3px;
  padding: 0 4px;
  margin: 0 4px 2px 0;
}

.cov-rule.dim {
  color: var(--muted);
  background: var(--bg2);
  text-decoration: line-through;
}

.cov-none {
  font-size: 12px;
  color: var(--muted);
}

.cov-status {
  display: inline-block;
  font-size: 12px;
  font-weight: 600;
  border-radius: 4px;
  padding: 0 8px;
  white-space: nowrap;
}

.cov-row-link {
  cursor: pointer;
}

.cov-row-link:hover td {
  background: var(--blue-bg, #e6f4ff);
}

.cov-more {
  display: block;
  margin: 8px 0 0;
  font-size: 12px;
  color: var(--blue-dim, #2090f0);
  background: none;
  border: none;
  padding: 0;
  cursor: pointer;
}

/* ---- 补充提示 ---- */
.hint-entry {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 6px 12px;
  margin-bottom: 6px;
  border-left: 3px solid #13c2c2;
  border-radius: 6px;
  background: #e6fffb;
  font-size: 13px;
  line-height: 1.6;
  cursor: pointer;
}

.hint-entry:hover {
  filter: brightness(0.98);
}

.hint-kind {
  flex-shrink: 0;
  font-size: 11px;
  font-weight: 600;
  border-radius: 3px;
  padding: 0 6px;
  color: #08979c;
  background: #b5f5ec;
}

.hint-kind.precheck {
  color: #8957c7;
  background: #efdbff;
}

.hint-sev {
  flex-shrink: 0;
  font-size: 11px;
  font-weight: 700;
  border-radius: 3px;
  padding: 0 6px;
}

.hint-rule {
  flex-shrink: 0;
  font-size: 12px;
  color: var(--sub, #666);
}

.hint-text {
  color: var(--text);
  word-break: break-word;
}

.hint-flag {
  flex-shrink: 0;
  font-size: 11px;
  color: #8957c7;
  border: 1px solid #d9c2f5;
  border-radius: 3px;
  padding: 0 4px;
  background: #f9f0ff;
}

.pending-box {
  display: flex;
  align-items: center;
  gap: 12px;
  font-size: 13px;
  color: var(--sub, #666);
}

.gen-btn {
  font-size: 13px;
  color: #fff;
  background: var(--blue-dim, #2090f0);
  border: none;
  border-radius: 6px;
  padding: 5px 14px;
  cursor: pointer;
}

.gen-btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.spin {
  width: 14px;
  height: 14px;
  border: 2px solid var(--line);
  border-top-color: var(--blue-dim, #2090f0);
  border-radius: 50%;
  animation: overall-spin 0.9s linear infinite;
  flex-shrink: 0;
}

@keyframes overall-spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
