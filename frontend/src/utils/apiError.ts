/**
 * 提取后端错误响应里面向用户的文案。
 *
 * 后端错误体三种形态：detail 为字符串（如"项目不存在或无权访问"），
 * 或为对象且含 message 字段（402 余额不足、409 已有检查任务在执行等计费闸门），
 * 或为 FastAPI 请求体校验错误数组（见 validationErrorText）。
 * 取不到时返回空串，由调用方回退到各自的兜底文案。
 */
export function apiErrorText(err: unknown): string {
  const detail = (err as { response?: { data?: { detail?: unknown } } } | null | undefined)?.response
    ?.data?.detail
  if (typeof detail === 'string' && detail.trim()) return detail
  if (Array.isArray(detail)) return validationErrorText(detail)
  if (detail && typeof detail === 'object' && 'message' in detail) {
    const msg = (detail as { message?: unknown }).message
    if (typeof msg === 'string' && msg.trim()) return msg
  }
  return ''
}

/** 校验错误路径里常见字段的中文label；未登记的字段原样显示字段名。 */
const FIELD_LABELS: Record<string, string> = {
  spec: '章节',
  title: '标题',
  type: '类型',
  level: '层级',
  summary: '摘要',
  article_count: '段落数',
  text_count: '每段字数',
  charts: '图表',
  points: '图表要点',
  instruction: '指令',
  outline_depth: '目录层数',
  generation_options: '生成要求',
  word_count: '字数',
  parts: '生成内容',
  answers: '作答',
  answer: '回答',
  questions: '问题',
  question: '问题',
}

interface ValidationErrorItem {
  type?: unknown
  loc?: unknown
  msg?: unknown
  ctx?: unknown
}

/** ["body", "spec", 0, "title"] → "第 1 个章节的标题"；["body", "instruction"] → "指令"。 */
function fieldLabel(loc: unknown[]): string {
  const parts: string[] = []
  loc.forEach((segment, index) => {
    if (segment === 'body') return
    if (typeof segment === 'number') {
      const parent = index > 0 ? FIELD_LABELS[String(loc[index - 1])] : undefined
      // 列表字段自己的名字已经入列：用「第 N 个<名字>」顶替它
      if (parent) parts.pop()
      parts.push(parent ? `第 ${segment + 1} 个${parent}` : `第 ${segment + 1} 项`)
      return
    }
    parts.push(FIELD_LABELS[String(segment)] || String(segment))
  })
  return parts.join('的')
}

function describeError(item: ValidationErrorItem): string {
  const ctx = (item.ctx && typeof item.ctx === 'object' ? item.ctx : {}) as Record<string, unknown>
  const bound = (key: string) => (ctx[key] == null ? '' : String(ctx[key]))
  const min = bound('min_length')
  const max = bound('max_length')
  switch (item.type) {
    case 'missing':
    case 'string_empty':
      return '不能为空'
    case 'string_too_long':
      return max ? `超出上限（最多 ${max} 字）` : '超出上限'
    case 'string_too_short':
      return min === '1' ? '不能为空' : min ? `长度不足（至少 ${min} 字）` : '长度不足'
    case 'too_long':
      return max ? `超出上限（最多 ${max} 个）` : '超出上限'
    case 'too_short':
      return min ? `至少需要 ${min} 个` : '数量不足'
    case 'greater_than_equal':
      return `不能小于 ${bound('ge')}`
    case 'greater_than':
      return `必须大于 ${bound('gt')}`
    case 'less_than_equal':
      return `不能大于 ${bound('le')}`
    case 'less_than':
      return `必须小于 ${bound('lt')}`
    case 'int_parsing':
    case 'int_type':
    case 'int_from_float':
      return '必须是整数'
    case 'float_parsing':
    case 'float_type':
      return '必须是数字'
    case 'literal_error':
    case 'enum':
      return '取值不合法'
    case 'string_pattern_mismatch':
    case 'string_type':
    case 'list_type':
    case 'dict_type':
    case 'model_type':
      return '格式不正确'
    case 'value_error':
      // 自定义校验器的文案原样在 msg 里（"Value error, <文案>"）
      return (typeof item.msg === 'string' ? item.msg : '').replace(/^Value error,\s*/, '') || '取值不合法'
    case 'json_invalid':
      return '请求内容不是合法的 JSON'
    default:
      return typeof item.msg === 'string' ? item.msg : ''
  }
}

/**
 * FastAPI 请求体校验错误（HTTP 422，detail 为 [{type, loc, msg, input, ctx}]）→ 一句可读中文。
 * 原始 detail 会把整个请求体回显在 input 里（保存大纲时 30KB），直接拼给用户既看不懂也撑爆提示；
 * 这里只取字段路径与原因。无法识别时返回空串。
 */
export function validationErrorText(detail: unknown): string {
  if (!Array.isArray(detail) || !detail.length) return ''
  const messages: string[] = []
  for (const raw of detail) {
    if (!raw || typeof raw !== 'object') continue
    const item = raw as ValidationErrorItem
    const reason = describeError(item)
    if (!reason) continue
    const label = Array.isArray(item.loc) ? fieldLabel(item.loc) : ''
    messages.push(label ? `${label}：${reason}` : reason)
  }
  if (!messages.length) return ''
  const shown = messages.slice(0, 3).join('；')
  return messages.length > 3 ? `${shown}；等 ${messages.length} 处问题` : shown
}
