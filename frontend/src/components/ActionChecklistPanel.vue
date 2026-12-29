<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type {
  ActionChecklist,
  ActionChecklistItem,
  ChecklistSeverity,
} from '@/types'
import { renderMarkdown } from '@/utils/markdown'

// 修改清单面板：跨大类的整体清单，一条问题一行。
// 纯展示 + 本地筛选组件；数据来自 overall_report.action_checklist（v2）或
// 父组件按 P0 粒度兜底生成的行。跳转（来源 → 分大类明细 / 关联评分项 → 评分表）
// 由父组件通过 open-source / open-score 事件处理。
const props = defineProps<{
  checklist: ActionChecklist
  // 从评分表跳过来时要高亮并展开的行键
  highlightKey?: string | null
}>()

const emit = defineEmits<{
  (e: 'open-source', item: ActionChecklistItem): void
  (e: 'open-score', key: string | null): void
}>()

const SEV_META: Record<ChecklistSeverity, { label: string; color: string; bg: string }> = {
  critical: { label: '严重', color: '#f5222d', bg: '#fff1f0' },
  major: { label: '重要', color: '#fa8c16', bg: '#fff7e6' },
  minor: { label: '一般', color: '#52c41a', bg: '#f6ffed' },
}
const SEVERITIES: ChecklistSeverity[] = ['critical', 'major', 'minor']

const severityFilter = ref<ChecklistSeverity | 'all'>('all')
const onlyConfirm = ref(false)
const onlyHints = ref(false)
const ruleFilter = ref('all')
const keyword = ref('')
const expanded = ref<Set<string>>(new Set())

const stats = computed(() => props.checklist.stats)

// 主行（统计条按主行计数）；同组其余行折叠在主行里
const primaryRows = computed(() => props.checklist.items.filter((r) => r.group_primary))

// 提示性行（其他观察 / 预检提示）：不是本规则的不符合项；旧报告的 stats 里没有 hints，按行数
const hintCount = computed(() => primaryRows.value.filter((r) => r.hint).length)

function membersOf(row: ActionChecklistItem): ActionChecklistItem[] {
  if (!row.group_id) return []
  return props.checklist.items.filter((r) => r.group_id === row.group_id && !r.group_primary)
}

const ruleOptions = computed(() => {
  const map = new Map<string, { code: string; name: string; count: number }>()
  for (const r of primaryRows.value) {
    const cur = map.get(r.rule_code)
    if (cur) cur.count += 1
    else map.set(r.rule_code, { code: r.rule_code, name: r.rule_name, count: 1 })
  }
  return Array.from(map.values()).sort((a, b) => (a.code < b.code ? -1 : a.code > b.code ? 1 : 0))
})

const isFiltered = computed(
  () =>
    severityFilter.value !== 'all' ||
    onlyConfirm.value ||
    onlyHints.value ||
    ruleFilter.value !== 'all' ||
    keyword.value.trim() !== '',
)

const visibleRows = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  return primaryRows.value.filter((r) => {
    if (severityFilter.value !== 'all' && r.severity !== severityFilter.value) return false
    if (onlyConfirm.value && !r.needs_confirmation) return false
    if (onlyHints.value && !r.hint) return false
    if (ruleFilter.value !== 'all' && r.rule_code !== ruleFilter.value) return false
    if (kw) {
      const hay = `${r.title}\n${r.problem}\n${r.fix}\n${r.check_item}\n${r.location?.doc ?? ''}`.toLowerCase()
      if (!hay.includes(kw)) return false
    }
    return true
  })
})

function toggleSeverity(sev: ChecklistSeverity) {
  severityFilter.value = severityFilter.value === sev ? 'all' : sev
}

function resetFilters() {
  severityFilter.value = 'all'
  onlyConfirm.value = false
  onlyHints.value = false
  ruleFilter.value = 'all'
  keyword.value = ''
}

const HINT_LABELS: Record<string, string> = { precheck: '预检', observation: '观察' }

function hintLabel(row: ActionChecklistItem): string {
  return HINT_LABELS[row.hint ?? ''] ?? '提示'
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

function pagesText(row: ActionChecklistItem): string {
  const pages = row.location?.pages ?? []
  return pages.length ? `第 ${pages.join('、')} 页` : ''
}

// P0 行的标题就是说明的第一句，不重复出
function showTitle(row: ActionChecklistItem): boolean {
  if (!row.title) return false
  const norm = (s: string) => s.replace(/[\s*`~_]+/g, '')
  const core = row.title.replace(/…+$/, '')
  return !norm(row.problem).startsWith(norm(core))
}

function fixText(row: ActionChecklistItem): string {
  if (row.fix) return row.fix
  if (row.parent_suggestion) return `（整项建议）${row.parent_suggestion}`
  return ''
}

const hasDegraded = computed(
  () => props.checklist.mode === 'mixed' || (props.checklist.degraded?.length ?? 0) > 0,
)
const degradedText = computed(() => {
  const lines = [...(props.checklist.degraded ?? [])]
  if (props.checklist.mode === 'mixed') lines.unshift('部分大类未能逐条拆分，对应行按条目或检查项给出，粒度较粗。')
  return lines.join('\n')
})

function sevStyle(sev: ChecklistSeverity) {
  const m = SEV_META[sev]
  return { color: m.color, background: m.bg }
}

// 评分表 / 要求覆盖对照表 / 补充提示跳转过来：清掉会把目标行藏起来的筛选，展开并滚动到对应行
// （同组次要行定位到其主行）
watch(
  () => props.highlightKey,
  (key) => {
    if (!key) return
    const target = props.checklist.items.find((r) => r.key === key)
    if (!target) return
    const primaryKey = target.group_primary ? target.key : (target.group_id ? findPrimaryKey(target.group_id) : target.key)
    if (!primaryKey) return
    resetFilters() // 只看「补充提示」「待确认」或某个等级时，从别处定位过来的行会被筛掉
    const next = new Set(expanded.value)
    next.add(primaryKey)
    expanded.value = next
    requestAnimationFrame(() => {
      const el = document.querySelector(`[data-row-key="${primaryKey}"]`)
      el?.scrollIntoView({ block: 'center', behavior: 'smooth' })
    })
  },
  { immediate: true },
)

function findPrimaryKey(groupId: string): string | null {
  return props.checklist.items.find((r) => r.group_id === groupId && r.group_primary)?.key ?? null
}
</script>

<template>
  <div class="checklist-panel">
    <div class="cl-head">
      <div class="cl-title-row">
        <span class="cl-title">修改清单</span>
        <span class="cl-total">共 {{ stats.total }} 项</span>
        <span
          v-if="hasDegraded"
          class="cl-tag cl-tag-warn"
          :title="degradedText"
        >部分行粒度较粗</span>
        <span v-if="stats.grouped_duplicates" class="cl-muted">
          已折叠 {{ stats.grouped_duplicates }} 条跨大类重复
        </span>
        <span
          v-if="hintCount"
          class="cl-muted"
          title="「观察」= 子代理顺带注意到的、不属于本规则范围的事；「预检」= 程序扫出来、报告没有覆盖到的线索。它们不计涉废标、不进风险条目。"
        >含 {{ hintCount }} 条补充提示（不是查出来的问题）</span>
      </div>

      <!-- 统计条即筛选：等级分段 + 待确认开关 + 提示开关 -->
      <div class="cl-filters">
        <button
          v-for="sev in SEVERITIES"
          :key="sev"
          :class="['cl-chip', { active: severityFilter === sev }]"
          :style="sevStyle(sev)"
          @click="toggleSeverity(sev)"
        >
          {{ SEV_META[sev].label }} {{ stats[sev] }}
        </button>
        <button
          :class="['cl-chip', 'chip-confirm', { active: onlyConfirm }]"
          @click="onlyConfirm = !onlyConfirm"
        >
          待确认 {{ stats.needs_confirmation }}
        </button>
        <button
          v-if="hintCount"
          :class="['cl-chip', 'chip-hint', { active: onlyHints }]"
          @click="onlyHints = !onlyHints"
        >
          补充提示 {{ hintCount }}
        </button>
        <select v-model="ruleFilter" class="cl-select">
          <option value="all">全部大类</option>
          <option v-for="r in ruleOptions" :key="r.code" :value="r.code">
            {{ r.name }}（{{ r.count }}）
          </option>
        </select>
        <input v-model="keyword" class="cl-search" placeholder="搜索问题、建议、位置" />
        <button v-if="isFiltered" class="cl-clear" @click="resetFilters">清除筛选</button>
      </div>
    </div>

    <div class="cl-table-wrap">
      <table class="cl-table">
        <thead>
          <tr>
            <th class="c-seq">#</th>
            <th class="c-sev">等级</th>
            <th class="c-loc">位置</th>
            <th>问题</th>
            <!-- 固定列宽布局只认第一行的宽度：c-fix 原来只写在 td 上，表头也要带 -->
            <th class="c-fix">修改建议</th>
            <th class="c-src">来源</th>
          </tr>
        </thead>
        <tbody>
          <template v-for="row in visibleRows" :key="row.key">
            <tr
              :class="['cl-row', `row-${row.severity}`, { highlight: highlightKey === row.key || (row.group_id && highlightKey && membersOf(row).some((m) => m.key === highlightKey)) }]"
              :data-row-key="row.key"
              @click="toggle(row.key)"
            >
              <td class="c-seq">{{ row.seq }}</td>
              <td class="c-sev">
                <span class="cl-sev-badge" :style="sevStyle(row.severity)">{{ SEV_META[row.severity].label }}</span>
                <div class="cl-sev-marks">
                  <span v-if="row.rejection_related" class="cl-mark mark-reject">涉废标</span>
                  <span v-if="row.needs_confirmation" class="cl-mark mark-confirm">待确认</span>
                  <span
                    v-if="row.hint"
                    class="cl-mark"
                    :class="row.hint === 'precheck' ? 'mark-precheck' : 'mark-observe'"
                  >{{ hintLabel(row) }}</span>
                </div>
              </td>
              <td class="c-loc">
                <div>{{ pagesText(row) || '—' }}</div>
                <div v-if="row.location?.doc" class="cl-loc-doc" :title="row.location.doc">{{ row.location.doc }}</div>
              </td>
              <td class="c-problem">
                <div v-if="showTitle(row)" class="cl-row-title">{{ row.title }}</div>
                <div
                  v-if="row.problem"
                  :class="['cl-rich', 'cl-clamp', { 'clamp-1': showTitle(row) }]"
                  v-html="renderMarkdown(row.problem)"
                ></div>
                <div v-if="row.needs_confirmation && row.confirm_reason" class="cl-confirm-reason">
                  需人工确认：{{ row.confirm_reason }}
                </div>
                <button
                  v-if="membersOf(row).length"
                  class="cl-group-btn"
                  :title="membersOf(row).map((m) => `${m.rule_code} ${m.title}`).join('\n')"
                  @click.stop="toggle(row.key)"
                >
                  另 {{ membersOf(row).length }} 条同类
                </button>
              </td>
              <td class="c-fix">
                <div
                  v-if="fixText(row)"
                  :class="['cl-rich', 'cl-clamp', { derived: row.fix_derived || !row.fix }]"
                  v-html="renderMarkdown(fixText(row))"
                ></div>
                <span v-else class="cl-muted">—</span>
                <div v-if="row.score_refs?.length" class="cl-score-refs">
                  关联评分项：
                  <button
                    v-for="k in row.score_refs"
                    :key="k"
                    class="cl-ref-link"
                    @click.stop="emit('open-score', k)"
                  >{{ k }}</button>
                </div>
              </td>
              <td class="c-src">
                <button class="cl-source" title="在分大类明细中查看" @click.stop="emit('open-source', row)">
                  {{ row.rule_name }}
                  <span v-if="row.check_no >= 1 && row.check_no < 90" class="cl-source-sub">检查项 {{ row.check_no }}</span>
                </button>
              </td>
            </tr>

            <tr v-if="isExpanded(row.key)" class="cl-detail-row">
              <td colspan="6">
                <div class="cl-detail">
                  <div v-if="row.problem" class="cl-detail-block">
                    <span class="cl-label">问题全文</span>
                    <div class="cl-rich" v-html="renderMarkdown(row.problem)"></div>
                  </div>
                  <div v-if="row.basis" class="cl-detail-block">
                    <span class="cl-label">依据</span>
                    <div class="cl-rich" v-html="renderMarkdown(row.basis)"></div>
                  </div>
                  <div v-if="fixText(row)" class="cl-detail-block">
                    <span class="cl-label">修改建议</span>
                    <div class="cl-rich" v-html="renderMarkdown(fixText(row))"></div>
                    <span v-if="row.fix_derived" class="cl-muted">（报告无对应建议，此句为按问题补写）</span>
                  </div>
                  <div v-if="row.location?.location_text" class="cl-detail-block">
                    <span class="cl-label">页码原文</span>
                    <span>{{ row.location.location_text }}</span>
                  </div>
                  <div v-if="row.severity_inherited" class="cl-detail-block">
                    <span class="cl-label">等级</span>
                    <span>报告未逐条标注，取所属检查项的等级（{{ SEV_META[row.severity].label }}）</span>
                  </div>
                  <div v-if="row.hint" class="cl-detail-block">
                    <span class="cl-label">性质</span>
                    <span>{{
                      row.hint === 'precheck'
                        ? '程序预检发现的线索，未经 AI 核实——不是查出来的不符合项，请人工对照原件确认'
                        : '子代理顺带注意到的、不属于本规则范围的事——不是查出来的不符合项，仅供参考'
                    }}</span>
                  </div>
                  <div v-if="membersOf(row).length" class="cl-detail-block">
                    <span class="cl-label">同组来源</span>
                    <ul class="cl-members">
                      <li v-for="m in membersOf(row)" :key="m.key">
                        <span class="cl-sev-badge cl-sev-badge-sm" :style="sevStyle(m.severity)">{{ SEV_META[m.severity].label }}</span>
                        <span class="cl-member-rule">{{ m.rule_name }}</span>
                        <span>{{ m.title || m.problem }}</span>
                        <button class="cl-ref-link" @click="emit('open-source', m)">查看</button>
                      </li>
                    </ul>
                  </div>
                </div>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
      <div v-if="!visibleRows.length" class="cl-empty">
        {{ primaryRows.length ? '没有符合筛选条件的条目' : '无不合规项' }}
      </div>
    </div>
  </div>
</template>

<style scoped>
.checklist-panel {
  border: 1px solid var(--line);
  border-radius: var(--r);
  background: var(--bg1);
  overflow: hidden;
}

.cl-head {
  padding: 12px 16px;
  border-bottom: 1px solid var(--line);
}

.cl-title-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.cl-title {
  font-size: 16px;
  font-weight: 700;
  color: var(--text);
}

.cl-total {
  font-size: 13px;
  color: var(--sub, #666);
}

.cl-muted {
  font-size: 12px;
  color: var(--muted);
}

.cl-tag {
  font-size: 11px;
  border-radius: 4px;
  padding: 1px 6px;
  border: 1px solid var(--line);
  cursor: help;
}

.cl-tag-warn {
  color: #fa8c16;
  border-color: #ffd591;
  background: #fff7e6;
}

.cl-filters {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 10px;
}

.cl-chip {
  font-size: 12px;
  font-weight: 600;
  padding: 3px 10px;
  border-radius: 12px;
  border: 1px solid var(--line);
  background: var(--bg2);
  color: var(--sub, #666);
  cursor: pointer;
}

.cl-chip.active {
  box-shadow: 0 0 0 2px currentColor;
}

.chip-confirm {
  color: #8957c7;
  background: #f9f0ff;
  border-color: #d9c2f5;
}

.cl-select,
.cl-search {
  font-size: 13px;
  padding: 4px 8px;
  border: 1px solid var(--line);
  border-radius: 6px;
  background: var(--bg1);
  color: var(--text);
  max-width: 240px;
}

.cl-search {
  min-width: 200px;
}

.cl-clear {
  font-size: 12px;
  color: var(--blue-dim, #2090f0);
  background: none;
  border: none;
  cursor: pointer;
}

.cl-table-wrap {
  overflow-x: auto;
}

.cl-table {
  width: 100%;
  /* 2026-11-29 预发布冒烟：自动布局下，一条不换行的长「位置」会把表撑出容器（实测 1457px > 1088px），
     「问题」列被压到 77px、一行三四个字，「来源」列被挤出视口——省略号要等列宽定下来才会生效。
     固定列宽布局让下面声明的宽度真正生效；窄屏时由外层 .cl-table-wrap 横向滚动，而不是把列压扁。 */
  table-layout: fixed;
  min-width: 880px;
  border-collapse: collapse;
  font-size: 13px;
}

.cl-table thead th {
  font-size: 12px;
  font-weight: 600;
  color: var(--muted);
  text-align: left;
  padding: 8px 10px;
  border-bottom: 1px solid var(--line);
  background: var(--bg2);
  white-space: nowrap;
}

.cl-table td {
  padding: 10px;
  border-bottom: 1px solid var(--line);
  vertical-align: top;
  line-height: 1.6;
}

.cl-row {
  cursor: pointer;
}

.cl-row:hover td {
  background: var(--bg2);
}

.cl-row.highlight td {
  background: var(--blue-bg, #e6f4ff);
}

.cl-row.row-critical td:first-child {
  box-shadow: inset 3px 0 0 #f5222d;
}

.cl-row.row-major td:first-child {
  box-shadow: inset 3px 0 0 #fa8c16;
}

.cl-row.row-minor td:first-child {
  box-shadow: inset 3px 0 0 #52c41a;
}

.c-seq {
  width: 44px;
  text-align: center;
  color: var(--muted);
  white-space: nowrap;
}

.c-sev {
  width: 92px;
  white-space: nowrap;
}

.c-loc {
  width: 110px;
  color: var(--sub, #666);
}

.cl-loc-doc {
  font-size: 12px;
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.c-fix {
  width: 26%;
}

.c-src {
  width: 200px;
}

.cl-sev-badge {
  display: inline-block;
  font-size: 12px;
  font-weight: 700;
  padding: 0 8px;
  border-radius: 4px;
}

.cl-sev-badge-sm {
  font-size: 11px;
}

.cl-sev-marks {
  display: flex;
  gap: 4px;
  margin-top: 4px;
  flex-wrap: wrap;
}

.cl-mark {
  font-size: 11px;
  border-radius: 3px;
  padding: 0 4px;
  border: 1px solid;
}

.mark-reject {
  color: #f5222d;
  border-color: #ffa39e;
  background: #fff1f0;
}

.mark-confirm {
  color: #8957c7;
  border-color: #d9c2f5;
  background: #f9f0ff;
}

.mark-precheck {
  color: #8957c7;
  border-color: #d3adf7;
  background: #f9f0ff;
}

.mark-observe {
  color: #08979c;
  border-color: #87e8de;
  background: #e6fffb;
}

.chip-hint {
  color: #08979c;
  background: #e6fffb;
  border-color: #87e8de;
}

.cl-row-title {
  font-weight: 600;
  color: var(--text);
  margin-bottom: 2px;
}

.cl-rich {
  word-break: break-word;
}

.cl-rich :deep(p) {
  margin: 0;
}

.cl-rich :deep(ul),
.cl-rich :deep(ol) {
  margin: 0;
  padding-left: 1.3em;
}

.cl-rich :deep(table) {
  font-size: 12px;
}

.cl-clamp {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 3;
  overflow: hidden;
  color: var(--text);
}

.cl-clamp.clamp-1 {
  -webkit-line-clamp: 1;
}

.cl-clamp.derived {
  color: var(--sub, #666);
}

.cl-confirm-reason {
  font-size: 12px;
  color: #8957c7;
  margin-top: 4px;
}

.cl-group-btn,
.cl-ref-link,
.cl-source {
  font-size: 12px;
  color: var(--blue-dim, #2090f0);
  background: none;
  border: none;
  padding: 0;
  cursor: pointer;
  text-align: left;
}

.cl-group-btn {
  margin-top: 4px;
  border-bottom: 1px dashed currentColor;
}

.cl-ref-link {
  margin: 0 2px;
  text-decoration: underline;
}

.cl-source {
  line-height: 1.5;
  /* 原为 nowrap：固定列宽下规则名过长会溢出「来源」列（它是最后一列，溢出会重新撑出横向滚动） */
  white-space: normal;
  word-break: break-word;
  text-align: left;
}

.cl-source-sub {
  display: block;
  font-size: 11px;
  color: var(--muted);
}

.cl-score-refs {
  margin-top: 4px;
  font-size: 12px;
  color: var(--muted);
}

.cl-detail-row td {
  background: #fafafa;
  padding: 12px 16px 14px 64px;
}

.cl-detail-block {
  margin-bottom: 8px;
  font-size: 13px;
  color: var(--text);
}

.cl-label {
  display: inline-block;
  min-width: 64px;
  color: var(--muted);
  font-size: 12px;
  margin-right: 6px;
}

.cl-members {
  margin: 0;
  padding-left: 0;
  list-style: none;
}

.cl-members li {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin: 4px 0;
}

.cl-member-rule {
  color: var(--sub, #666);
  white-space: nowrap;
}

.cl-empty {
  text-align: center;
  color: var(--muted);
  padding: 32px 0;
  font-size: 13px;
}

@media (max-width: 767px) {
  .cl-search {
    min-width: 0;
    flex: 1;
  }

  .cl-detail-row td {
    padding-left: 16px;
  }
}
</style>
