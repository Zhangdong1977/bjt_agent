// 修改清单的前端兜底行（P0 粒度：一个不合规明细一行），与后端
// backend/services/review_consolidation/common.py 的 build_check_item_rows 同口径。
// 用于旧任务（schema_version=1，报告里没有 action_checklist）和汇总层降级时的展示。
import type {
  ActionChecklist,
  ActionChecklistItem,
  ChecklistHintKind,
  ChecklistOrigin,
  ChecklistSeverity,
  ReviewResult,
} from '@/types'

const REJECTION_RULE_DOC_CODES = new Set(['A009', 'B001', 'C001'])
const SEVERITIES: ChecklistSeverity[] = ['critical', 'major', 'minor']
const SEVERITY_RANK: Record<ChecklistSeverity, number> = { critical: 3, major: 2, minor: 1 }
const SEVERITY_LABELS: Record<ChecklistSeverity, string> = {
  critical: '严重',
  major: '重要',
  minor: '一般',
}
const NEEDS_CONFIRMATION_RE = /无法确认|待确认|未能确认|无法核实|未能核实|待核实/
// 提示性明细的检查项名是约定值（后端 HINT_CHECK_ITEMS），与后端 review_consolidation.common.hint_row 同口径
const HINT_CHECK_ITEMS: Array<[string, ChecklistHintKind]> = [
  ['其他观察（非本规则范围）', 'observation'],
  ['预检提示（未经 AI 确认）', 'precheck'],
]
const PRECHECK_CONFIRM_REASON = '程序预检发现的线索，未经 AI 核实，请人工确认'
// 未对上 todo.check_items 的检查项在行键里使用的序号起点
const UNMATCHED_CHECK_NO_BASE = 90
const P0_TITLE_MAX = 60
const P0_BASIS_MAX = 200

type Row = ActionChecklistItem & { unit: string }

interface Pack {
  ruleName: string
  ident: string
  named: boolean
  checkNo: number
  findings: ReviewResult[]
}

const text = (value: unknown): string =>
  value === null || value === undefined ? '' : String(value).trim()

const truncate = (value: unknown, limit: number): string => {
  const s = text(value)
  return s.length <= limit ? s : `${s.slice(0, limit)}…`
}

export function ruleDocCode(name: unknown): string {
  return String(name ?? '')
    .split(' ')[0]
    .replace('.md', '')
}

export function ruleDocLabel(name: unknown): string {
  return text(name)
    .replace('.md', '')
    .trim() || '未分类'
}

function normalizeSeverity(severity: unknown): ChecklistSeverity {
  const s = String(severity ?? '').toLowerCase()
  return SEVERITIES.includes(s as ChecklistSeverity) ? (s as ChecklistSeverity) : 'major'
}

// 检查项名比对用的归一化：去掉空白、下划线与全部标点符号
const normName = (value: unknown): string =>
  String(value ?? '').replace(/[\p{P}\p{S}\s_]+/gu, '')

// 检查项名是不是提示性明细的约定名（全角 / 半角括号的差别按标点归一）
function hintKindOf(checkItem: unknown): ChecklistHintKind | undefined {
  const target = normName(checkItem)
  if (!target) return undefined
  return HINT_CHECK_ITEMS.find(([name]) => normName(name) === target)?.[1]
}

export function stripMd(value: unknown): string {
  let t = value === null || value === undefined ? '' : String(value)
  t = t.replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
  t = t.replace(/<\/?br\s*\/?>/gi, ' ')
  t = t.replace(/<[^>]+>/g, '')
  t = t.replace(/^#{1,6}\s*/gm, '')
  t = t.replace(/^\s{0,3}>\s?/gm, '')
  t = t.replace(/^\s*[-*+•]\s+/gm, '')
  t = t.replace(/(\*\*\*|___)(.+?)\1/g, '$2')
  t = t.replace(/(\*\*|__)(.+?)\1/g, '$2')
  t = t.replace(/(^|[^\w])([*_])(\S(?:.*?\S)?)\2(?![\w*])/g, '$1$3')
  // 落单的加粗标记（与后端 stripMd 同口径）
  t = t.replace(/\*\*/g, '')
  t = t.replace(/~~(.+?)~~/g, '$1')
  t = t.replace(/`/g, '')
  t = t.replace(/[ \t\u3000]+/g, ' ')
  return t.trim()
}

export function firstSentence(value: unknown, limit: number): string {
  const s = stripMd(value)
  if (!s) return ''
  const m = /[。！？!?；;]\s*|\n+/.exec(s)
  const head = (m ? s.slice(0, m.index) : s).replace(/^[ ：:，,、\-—]+|[ ：:，,、\-—]+$/g, '')
  return truncate(head, limit)
}

function checkItemNo(checkItem: string, checkItems: unknown): number {
  if (!checkItem || !Array.isArray(checkItems)) return 0
  const target = normName(checkItem)
  if (!target) return 0
  let fallback = 0
  for (let idx = 0; idx < checkItems.length; idx++) {
    const pos = idx + 1
    const ci = checkItems[idx]
    if (!ci || typeof ci !== 'object') continue
    const raw = ci as Record<string, unknown>
    const name = normName(raw.name ?? raw.title)
    if (!name) continue
    if (name === target) {
      const index = raw.index
      return typeof index === 'number' && Number.isInteger(index) && index >= 1 && index <= 99
        ? index
        : pos
    }
    // 子 agent 偶尔改写标题的首尾：短的一方≥6 字且互为子串才认
    const shorter = Math.min(name.length, target.length)
    if (fallback === 0 && shorter >= 6 && (name.includes(target) || target.includes(name))) {
      fallback = pos
    }
  }
  return fallback
}

function indexPacks(findings: ReviewResult[], todos: any[]): Pack[] {
  const todoByName = new Map<string, any>()
  for (const todo of todos ?? []) {
    const name = text(todo?.rule_doc_name) || '未分类'
    if (!todoByName.has(name)) todoByName.set(name, todo)
  }

  const findingsByUnit = new Map<string, ReviewResult[]>()
  const namedByUnit = new Map<string, boolean>()
  const ordered: Array<[string, string]> = []
  for (const f of findings ?? []) {
    if (f?.is_compliant) continue
    const ruleName = text(f?.rule_doc_name) || '未分类'
    const name = text(f?.check_item_name)
    const ident = name || text(f?.requirement_key)
    const unitKey = `${ruleName}\u0000${ident}`
    if (!findingsByUnit.has(unitKey)) {
      findingsByUnit.set(unitKey, [])
      namedByUnit.set(unitKey, Boolean(name))
      ordered.push([ruleName, ident])
    }
    findingsByUnit.get(unitKey)!.push(f)
  }

  const packsByNo = new Map<string, Pack>()
  const unmatchedSeq = new Map<string, number>()
  const packs: Pack[] = []
  for (const [ruleName, ident] of ordered) {
    const unitKey = `${ruleName}\u0000${ident}`
    const todo = todoByName.get(ruleName)
    let checkNo = checkItemNo(ident, todo?.check_items)
    const packKey = `${ruleName}\u0000${checkNo}`
    let pack = checkNo >= 1 ? packsByNo.get(packKey) : undefined
    if (!pack) {
      pack = { ruleName, ident, named: namedByUnit.get(unitKey) ?? false, checkNo, findings: [] }
      if (checkNo >= 1) {
        packsByNo.set(packKey, pack)
      } else {
        const n = unmatchedSeq.get(ruleName) ?? 0
        unmatchedSeq.set(ruleName, n + 1)
        checkNo = UNMATCHED_CHECK_NO_BASE + n
      }
      pack.checkNo = checkNo
      packs.push(pack)
    }
    pack.findings.push(...(findingsByUnit.get(unitKey) ?? []))
  }
  return packs
}

function baseRow(pack: Pack, finding: ReviewResult): Row {
  const code = ruleDocCode(pack.ruleName)
  const hint = pack.named ? hintKindOf(pack.ident) : undefined
  let severity = normalizeSeverity(finding?.severity)
  // 其他观察一律一般；预检提示不超过重要（代码只做定位，不下严重的结论）——同后端 hint_row
  if (hint === 'observation') severity = 'minor'
  else if (hint === 'precheck' && SEVERITY_RANK[severity] > SEVERITY_RANK.major) severity = 'major'
  return {
    key: '',
    seq: null,
    origin: 'check_item',
    severity,
    severity_inherited: false,
    // 提示行不计涉废标：一条带否决字样的线索不该把废标风险等级抬高
    rejection_related: !hint && REJECTION_RULE_DOC_CODES.has(code),
    needs_confirmation: false,
    confirm_reason: null,
    ...(hint ? { hint } : {}),
    title: '',
    problem: '',
    fix: '',
    fix_derived: false,
    basis: '',
    location: { doc: '', pages: [], location_text: '' },
    rule_code: code,
    rule_name: ruleDocLabel(pack.ruleName),
    check_item: pack.named ? pack.ident : '未命名检查项',
    check_no: pack.checkNo,
    source_finding_id: finding?.id ?? null,
    source_quote: '',
    score_refs: [],
    group_id: null,
    group_primary: true,
    group_size: 1,
    unit: `${pack.ruleName}\u0000${pack.ident}`,
  }
}

// 等级降序 → 涉废标优先 → 待确认靠后 → 规则编码 → 检查项序号 → 首个页码 → 行键
function compareRows(a: Row, b: Row): number {
  const flag = (v: boolean) => (v ? 1 : 0)
  const firstPage = (r: Row) => {
    const p = r.location?.pages
    return p && p.length ? p[0] : Number.POSITIVE_INFINITY
  }
  const cmpText = (x: string, y: string) => (x < y ? -1 : x > y ? 1 : 0)
  return (
    SEVERITY_RANK[b.severity] - SEVERITY_RANK[a.severity] ||
    flag(a.rejection_related) - flag(b.rejection_related) ||
    flag(a.needs_confirmation) - flag(b.needs_confirmation) ||
    cmpText(a.rule_code, b.rule_code) ||
    a.check_no - b.check_no ||
    firstPage(a) - firstPage(b) ||
    cmpText(a.key, b.key)
  )
}

function finalize(items: Row[], degraded: string[]): ActionChecklist {
  // 行键 = 规则-检查项序号两位-行序两位，按包内行序生成
  const counters = new Map<string, number>()
  for (const row of items) {
    const n = (counters.get(row.unit) ?? 0) + 1
    counters.set(row.unit, n)
    row.key = `${row.rule_code}-${String(row.check_no).padStart(2, '0')}-${String(n).padStart(2, '0')}`
  }
  items.sort(compareRows)

  let seq = 0
  const dist: Record<ChecklistSeverity, number> = { critical: 0, major: 0, minor: 0 }
  const ruleModes: Record<string, ChecklistOrigin> = {}
  const rank: Record<ChecklistOrigin, number> = { atomic: 0, rule_split: 1, check_item: 2 }
  const origins = new Set<ChecklistOrigin>()
  const out: ActionChecklistItem[] = items.map(({ unit: _unit, ...row }) => {
    if (row.group_primary) {
      seq += 1
      row.seq = seq
      dist[row.severity] += 1
    }
    origins.add(row.origin)
    if (!(row.rule_code in ruleModes) || rank[row.origin] < rank[ruleModes[row.rule_code]]) {
      ruleModes[row.rule_code] = row.origin
    }
    return row
  })
  let mode: ActionChecklist['mode'] = 'check_item'
  if (out.length && origins.size === 1 && origins.has('atomic')) mode = 'atomic'
  else if (out.length && origins.has('atomic')) mode = 'mixed'

  return {
    mode,
    rule_modes: ruleModes,
    degraded,
    stats: {
      total: seq,
      critical: dist.critical,
      major: dist.major,
      minor: dist.minor,
      rejection_related: out.filter((r) => r.group_primary && r.rejection_related).length,
      needs_confirmation: out.filter((r) => r.group_primary && r.needs_confirmation).length,
      grouped_duplicates: out.filter((r) => !r.group_primary).length,
      hints: out.filter((r) => r.group_primary && r.hint).length,
    },
    items: out,
  }
}

export function buildCheckItemRows(findings: ReviewResult[], todos: any[]): ActionChecklist {
  const items: Row[] = []
  for (const pack of indexPacks(findings, todos)) {
    const displayName = pack.named ? pack.ident : '未命名检查项'
    for (const f of pack.findings) {
      const explanation = text(f?.explanation)
      const page =
        typeof f?.location_page === 'number' && Number.isInteger(f.location_page) && f.location_page > 0
          ? f.location_page
          : null
      const row = baseRow(pack, f)
      row.title = firstSentence(explanation, P0_TITLE_MAX) || displayName
      row.problem = explanation
      row.fix = text(f?.suggestion)
      row.basis = truncate(f?.requirement_content, P0_BASIS_MAX)
      row.location = {
        doc: '',
        pages: page ? [page] : [],
        location_text: page ? `第 ${page} 页` : '',
      }
      if (row.hint === 'precheck') {
        row.needs_confirmation = true
        row.confirm_reason = PRECHECK_CONFIRM_REASON
      } else {
        row.needs_confirmation = NEEDS_CONFIRMATION_RE.test(explanation)
      }
      items.push(row)
    }
  }
  return finalize(items, [])
}

export const CHECKLIST_SEVERITY_LABELS = SEVERITY_LABELS
