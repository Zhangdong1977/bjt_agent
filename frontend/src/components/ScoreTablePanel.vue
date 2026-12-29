<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { ScoreRowStatus, ScoreTable, ScoreTableRow } from '@/types'
import { renderMarkdown } from '@/utils/markdown'

// 预估评分表面板：招标文件评分办法逐项对账（mode=ledger），或兜底的 3 行大类级
// 预估（mode=category）。纯展示组件；"相关清单行"跳转由父组件处理。
const props = defineProps<{
  table: ScoreTable
  // 从修改清单跳过来时要高亮并展开的评分项键
  highlightKey?: string | null
}>()

const emit = defineEmits<{
  (e: 'open-checklist', key: string): void
}>()

const STATUS_META: Record<ScoreRowStatus, { label: string; color: string; bg: string }> = {
  estimated: { label: '已评估', color: '#389e0d', bg: '#f6ffed' },
  risk: { label: '有风险', color: '#d46b08', bg: '#fff7e6' },
  unquantified: { label: '无法量化', color: '#8957c7', bg: '#f9f0ff' },
  unassessed: { label: '未评估', color: '#8c8c8c', bg: '#f5f5f5' },
  not_applicable: { label: '不适用', color: '#8c8c8c', bg: '#f5f5f5' },
}

const expanded = ref<Set<string>>(new Set())

const rows = computed<ScoreTableRow[]>(() => props.table?.rows ?? [])
const totals = computed(() => props.table?.totals)
const isCategory = computed(() => props.table?.mode === 'category')

// 台账提取可能不完整：本次标了 incomplete，或复用的台账本身合计不平
const ledgerIncomplete = computed(() => {
  const status = props.table?.ledger_status
  return status === 'incomplete' || (status === 'reused' && props.table?.ledger?.balanced === false)
})

const unassessedRows = computed(() => rows.value.filter((r) => r.status === 'unassessed'))

interface GroupBlock {
  name: string
  rows: ScoreTableRow[]
  full: number | null
  low: number | null
  high: number | null
}

const groups = computed<GroupBlock[]>(() => {
  const map = new Map<string, ScoreTableRow[]>()
  for (const r of rows.value) {
    const name = r.group || '未分组'
    if (!map.has(name)) map.set(name, [])
    map.get(name)!.push(r)
  }
  return Array.from(map.entries()).map(([name, rs]) => {
    const nums = (field: 'full_score' | 'low' | 'high') =>
      rs.map((r) => r[field]).filter((v): v is number => typeof v === 'number')
    const sum = (vals: number[]) => (vals.length ? vals.reduce((a, b) => a + b, 0) : null)
    return {
      name,
      rows: rs,
      full: sum(nums('full_score')),
      low: sum(nums('low')),
      high: sum(nums('high')),
    }
  })
})

function band(low: number | null | undefined, high: number | null | undefined): string {
  if (typeof low !== 'number' || typeof high !== 'number') return '—'
  return low === high ? fmt(low) : `${fmt(low)}–${fmt(high)}`
}

function fmt(v: number | null | undefined): string {
  return typeof v === 'number' ? String(v) : '—'
}

function scoreText(r: ScoreTableRow): string {
  if (r.status === 'estimated') return fmt(r.estimated)
  if (r.status === 'risk') return band(r.low, r.high)
  return '—'
}

function lossText(r: ScoreTableRow): string {
  const full = r.full_score
  if (typeof full !== 'number') return '—'
  if (r.status === 'estimated' && typeof r.estimated === 'number') return fmt(full - r.estimated)
  if (r.status === 'risk' && typeof r.low === 'number' && typeof r.high === 'number') {
    return band(full - r.high, full - r.low)
  }
  if (r.status === 'unquantified') return `0–${fmt(full)}`
  return '—'
}

function toggle(key: string) {
  const next = new Set(expanded.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  expanded.value = next
}

function isExpanded(key: string) {
  return expanded.value.has(key)
}

function statusStyle(status: ScoreRowStatus) {
  const m = STATUS_META[status] ?? STATUS_META.unassessed
  return { color: m.color, background: m.bg }
}

// 修改清单跳转过来：展开并滚动到对应评分项
watch(
  () => props.highlightKey,
  (key) => {
    if (!key) return
    if (!rows.value.some((r) => r.key === key)) return
    const next = new Set(expanded.value)
    next.add(key)
    expanded.value = next
    requestAnimationFrame(() => {
      document.querySelector(`[data-score-key="${key}"]`)?.scrollIntoView({
        block: 'center',
        behavior: 'smooth',
      })
    })
  },
  { immediate: true },
)
</script>

<template>
  <div class="score-panel">
    <div class="sp-head">
      <div class="sp-title-row">
        <span class="sp-title">预估评分表</span>
        <span v-if="isCategory" class="sp-tag">大类级</span>
        <span v-else class="sp-tag sp-tag-ok">逐项对账</span>
      </div>

      <!-- 顶部结论行 -->
      <div v-if="!isCategory && totals" class="sp-summary">
        <span class="sp-summary-main">
          已评估：预估 <b>{{ band(totals.estimated_low, totals.estimated_high) }}</b> 分
          / 满分 <b>{{ fmt(totals.evaluated_full) }}</b> 分
        </span>
        <span v-if="totals.unquantified_full" class="sp-summary-part">
          其中 <b>{{ fmt(totals.unquantified_full) }}</b> 分无法量化
        </span>
        <span
          class="sp-summary-part sp-summary-muted"
          :title="unassessedRows.length ? `未评估项：${unassessedRows.map((r) => r.title).join('、')}` : ''"
        >
          未评估 <b>{{ fmt(totals.unassessed_full) }}</b> 分
        </span>
        <span v-if="table.stated_total !== null && table.stated_total !== undefined" class="sp-summary-part sp-summary-muted">
          招标文件总分 {{ fmt(table.stated_total) }} 分
        </span>
      </div>
      <div v-else-if="totals" class="sp-summary">
        <span class="sp-summary-main">
          按检查大类预估：<b>{{ band(totals.estimated_low, totals.estimated_high) }}</b> 分
          / 满分 <b>{{ fmt(totals.evaluated_full) }}</b> 分
        </span>
      </div>

      <p v-if="ledgerIncomplete" class="sp-note sp-note-warn">
        评分办法提取可能不完整，合计仅供参考。
      </p>
      <p v-if="isCategory" class="sp-note">
        未能按招标文件评分办法逐项对账，以下为按检查大类（业绩 / 企业证书 / 团队）给出的预估；
        其余评分项（如技术方案、价格分）不在本工具检查范围内。
      </p>
      <p v-else-if="!rows.length" class="sp-note">
        未在招标文件中定位到评分办法，无法逐项预估。
      </p>
      <p class="sp-note sp-note-disclaimer">
        预估得分由大模型依据投标文件现状估算，仅供参考，最终以评委评审为准。
      </p>
    </div>

    <div v-if="rows.length" class="sp-table-wrap">
      <table class="sp-table">
        <thead>
          <tr>
            <th>评分项</th>
            <th class="c-num">满分</th>
            <th class="c-num">预估得分</th>
            <th class="c-num">预估失分</th>
            <th>状态</th>
            <th>依据</th>
            <th class="c-num">可挽回</th>
            <th>相关清单行</th>
          </tr>
        </thead>
        <tbody>
          <template v-for="g in groups" :key="g.name">
            <tr v-if="!isCategory" class="sp-group-row">
              <td colspan="8">
                {{ g.name }}
                <span class="sp-group-full">满分 {{ fmt(g.full) }}</span>
              </td>
            </tr>
            <template v-for="r in g.rows" :key="r.key">
              <tr
                :class="['sp-row', { highlight: highlightKey === r.key }]"
                :data-score-key="r.key"
                @click="toggle(r.key)"
              >
                <td class="c-title">
                  <div class="sp-row-title">{{ r.no ? `${r.no} ` : '' }}{{ r.title }}</div>
                  <div v-if="isCategory" class="sp-row-sub">依据检查：{{ r.key }}</div>
                  <div v-else-if="r.checked_by?.length" class="sp-row-sub">依据检查：{{ r.checked_by.join('、') }}</div>
                </td>
                <td class="c-num">{{ fmt(r.full_score) }}</td>
                <td class="c-num c-score">{{ scoreText(r) }}</td>
                <td class="c-num">{{ lossText(r) }}</td>
                <td>
                  <span class="sp-status" :style="statusStyle(r.status)">{{ STATUS_META[r.status]?.label ?? r.status }}</span>
                </td>
                <td class="c-reason">
                  <div class="sp-clamp">{{ r.reason || (r.status === 'unassessed' ? '本工具未检查此项' : '—') }}</div>
                </td>
                <td class="c-num">{{ fmt(r.recoverable) }}</td>
                <td class="c-keys">
                  <template v-if="r.checklist_keys?.length">
                    <button
                      v-for="k in r.checklist_keys"
                      :key="k"
                      class="sp-key-link"
                      title="在修改清单中查看"
                      @click.stop="emit('open-checklist', k)"
                    >{{ k }}</button>
                  </template>
                  <span v-else class="sp-muted">—</span>
                </td>
              </tr>
              <tr v-if="isExpanded(r.key)" class="sp-detail-row">
                <td colspan="8">
                  <div class="sp-detail">
                    <div v-if="r.criteria" class="sp-detail-block">
                      <span class="sp-label">评分标准</span>
                      <div v-html="renderMarkdown(r.criteria)"></div>
                    </div>
                    <div v-if="r.reason" class="sp-detail-block">
                      <span class="sp-label">依据说明</span>
                      <div v-html="renderMarkdown(r.reason)"></div>
                    </div>
                    <div v-if="r.evidence" class="sp-detail-block">
                      <span class="sp-label">证据原文</span>
                      <div v-html="renderMarkdown(r.evidence)"></div>
                    </div>
                    <div v-if="typeof r.recoverable === 'number'" class="sp-detail-block">
                      <span class="sp-label">可挽回</span>
                      <span>整改后预计可挽回 {{ r.recoverable }} 分</span>
                    </div>
                  </div>
                </td>
              </tr>
            </template>
            <tr v-if="!isCategory" class="sp-subtotal-row">
              <td>{{ g.name }} 小计</td>
              <td class="c-num">{{ fmt(g.full) }}</td>
              <td class="c-num">{{ band(g.low, g.high) }}</td>
              <td colspan="5" class="sp-muted">
                <template v-if="typeof g.full === 'number' && typeof g.low === 'number'">
                  最多失分 {{ g.full - g.low }} 分
                </template>
              </td>
            </tr>
          </template>
          <tr v-if="!isCategory && totals" class="sp-total-row">
            <td>合计</td>
            <td class="c-num">{{ fmt(totals.total_full) }}</td>
            <td class="c-num">{{ band(totals.estimated_low, totals.estimated_high) }}</td>
            <td colspan="5" class="sp-muted">
              已评估满分 {{ fmt(totals.evaluated_full) }} 分；无法量化 {{ fmt(totals.unquantified_full) }} 分；未评估 {{ fmt(totals.unassessed_full) }} 分
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-else class="sp-empty">没有可展示的评分项。</div>

    <div v-if="table.tender_source?.length" class="sp-source">
      评分办法出处：{{ table.tender_source.map((s) => `${s.doc} · ${s.section}`).join('；') }}
    </div>
  </div>
</template>

<style scoped>
.score-panel {
  border: 1px solid var(--line);
  border-radius: var(--r);
  background: var(--bg1);
  overflow: hidden;
}

.sp-head {
  padding: 12px 16px;
  border-bottom: 1px solid var(--line);
}

.sp-title-row {
  display: flex;
  align-items: center;
  gap: 10px;
}

.sp-title {
  font-size: 16px;
  font-weight: 700;
  color: var(--text);
}

.sp-tag {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  border: 1px solid var(--line);
  color: var(--muted);
}

.sp-tag-ok {
  color: #389e0d;
  border-color: #b7eb8f;
  background: #f6ffed;
}

.sp-summary {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
  margin-top: 10px;
  font-size: 13px;
  color: var(--text);
}

.sp-summary b {
  font-size: 15px;
}

.sp-summary-part {
  color: var(--sub, #666);
}

.sp-summary-muted {
  color: var(--muted);
}

.sp-note {
  margin: 8px 0 0;
  font-size: 12px;
  color: var(--sub, #666);
  line-height: 1.6;
}

.sp-note-warn {
  color: #d46b08;
}

.sp-note-disclaimer {
  color: var(--muted);
}

.sp-table-wrap {
  overflow-x: auto;
}

.sp-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.sp-table th {
  font-size: 12px;
  font-weight: 600;
  color: var(--muted);
  text-align: left;
  padding: 8px 10px;
  border-bottom: 1px solid var(--line);
  background: var(--bg2);
  white-space: nowrap;
}

.sp-table td {
  padding: 8px 10px;
  border-bottom: 1px solid var(--line);
  vertical-align: top;
  line-height: 1.6;
}

.sp-row {
  cursor: pointer;
}

.sp-row:hover td {
  background: var(--bg2);
}

.sp-row.highlight td {
  background: var(--blue-bg, #e6f4ff);
}

.c-num {
  text-align: center;
  white-space: nowrap;
}

.c-score {
  font-weight: 700;
}

.c-title {
  min-width: 140px;
}

.c-reason {
  min-width: 200px;
  color: var(--sub, #666);
}

.c-keys {
  min-width: 90px;
}

.sp-row-title {
  color: var(--text);
}

.sp-row-sub {
  font-size: 11px;
  color: var(--muted);
}

.sp-status {
  display: inline-block;
  font-size: 12px;
  font-weight: 600;
  padding: 0 8px;
  border-radius: 4px;
  white-space: nowrap;
}

.sp-clamp {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
}

.sp-muted {
  color: var(--muted);
}

.sp-group-row td {
  background: var(--bg2);
  font-weight: 700;
  color: var(--text);
}

.sp-group-full {
  margin-left: 10px;
  font-weight: 400;
  color: var(--sub, #666);
}

.sp-subtotal-row td {
  background: #fafafa;
  font-weight: 600;
}

.sp-total-row td {
  background: var(--bg2);
  font-weight: 700;
  font-size: 14px;
}

.sp-detail-row td {
  background: #fafafa;
  padding: 12px 16px 14px 22px;
}

.sp-detail-block {
  margin-bottom: 8px;
  font-size: 13px;
  color: var(--text);
}

.sp-label {
  display: inline-block;
  min-width: 64px;
  color: var(--muted);
  font-size: 12px;
  margin-right: 6px;
}

.sp-key-link {
  display: inline-block;
  font-size: 11px;
  color: var(--blue-dim, #2090f0);
  background: none;
  border: 1px solid currentColor;
  border-radius: 3px;
  padding: 0 4px;
  margin: 1px 2px;
  cursor: pointer;
}

.sp-empty {
  text-align: center;
  color: var(--muted);
  padding: 32px 0;
  font-size: 13px;
}

.sp-source {
  padding: 8px 16px;
  font-size: 11px;
  color: var(--muted);
  border-top: 1px solid var(--line);
}

@media (max-width: 767px) {
  .sp-detail-row td {
    padding-left: 16px;
  }
}
</style>
