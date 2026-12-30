<script setup lang="ts">
/**
 * 历史标书：标书检查 / 标书查重的项目，和暗标检查（方案化流程）的历次检查，在同一张表里。
 *
 * - 类型筛选多一项「暗标检查」；「全部类型」下两类记录按时间从新到旧混排，项目之间保持接口给的次序。
 *   搜索按项目名称 / 文件名（暗标检查还可以按方案名称）过滤；分页沿用原来的做法：取全量，表格在前端分页。
 * - 暗标检查每行：文件名、规则（方案）名称、问题数量、检查时间；「查看报告」进报告页，
 *   「批注文档」一列直接嵌任务 20 的下载组件（检查完成且问题数量大于 0 时可点）。
 * - 旧流程任务（channel=plugin_legacy，在 Word 插件里粘贴要求发起的）：规则名称显示「旧版检查」，
 *   问题数量、查看报告、批注文档都是占位——旧流程的结果不在网页报告里，也没有批注文档。
 * - 桌面是表格；767px 以下（插件面板一类的窄面板）表头收起、每条记录摊成一张小卡，字段名显示在值前面，
 *   整页不横向滚动。
 */
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useProjectStore } from '@/stores/project'
import { message } from 'ant-design-vue'
import type { Project } from '@/types'
import AnnotatedDocumentDownload from '@/components/blind-check/AnnotatedDocumentDownload.vue'
import { formatReportTime, taskStatusColor, taskStatusLabel } from '@/components/blind-check/reportDisplay'
import { listAllBlindCheckTasks } from '@/api/blindCheck'
import type { BlindCheckTaskListItem } from '@/api/blindCheck'
import { apiErrorText } from '@/utils/apiError'

const router = useRouter()
const projectStore = useProjectStore()

const searchText = ref('')
const typeFilter = ref<TypeFilter>('all')

// 暗标检查任务：取全量（与项目合并后由表格在前端分页）
const blindTasks = ref<BlindCheckTaskListItem[]>([])
const blindLoading = ref(false)
const blindError = ref('')

async function loadBlindTasks() {
  blindLoading.value = true
  blindError.value = ''
  try {
    blindTasks.value = await listAllBlindCheckTasks()
  } catch (error) {
    // 取不到暗标检查记录不影响项目列表：留一句可重试的提示
    blindError.value = apiErrorText(error) || '暗标检查记录加载失败，请稍后重试'
  } finally {
    blindLoading.value = false
  }
}

onMounted(() => {
  projectStore.fetchProjects()
  loadBlindTasks()
})

type TypeFilter = 'all' | 'review' | 'duplicate' | 'blind'

/** 表格的一行：一个项目（标书检查 / 查重），或一次暗标检查 */
type ProjectRow = { kind: 'project'; key: string; data: Project }
type BlindRow = { kind: 'blind'; key: string; data: BlindCheckTaskListItem }
type HistoryRow = ProjectRow | BlindRow

/** 表格里暗标检查的各列；项目行在这些列上显示占位 */
type HistoryColumnKey =
  | 'name'
  | 'project_type'
  | 'description'
  | 'scheme_name'
  | 'violation_total'
  | 'created_at'
  | 'action'
  | 'annotated'

/** 表格单元格插槽里的 record 是 any：按行的种类取出带类型的数据 */
function projectOf(record: HistoryRow): Project {
  return record.data as Project
}

function blindOf(record: HistoryRow): BlindCheckTaskListItem {
  return record.data as BlindCheckTaskListItem
}

/** 旧流程任务：没有方案，结果不在网页报告里，也没有批注文档 */
function isLegacy(task: BlindCheckTaskListItem): boolean {
  return task.channel === 'plugin_legacy'
}

/** 检查时间：完成时间优先，其次开始时间，再其次是创建时间（与报告页同一规则） */
function checkedTime(task: BlindCheckTaskListItem): string {
  return formatReportTime(task.completed_at || task.started_at || task.created_at)
}

/** 单元格里只有占位的列：项目行在暗标检查的三列上 */
function isPlaceholderCell(row: HistoryRow, key: HistoryColumnKey): boolean {
  if (row.kind === 'project') return key === 'scheme_name' || key === 'violation_total' || key === 'annotated'
  return false
}

/** 给占位的单元格打上 is-placeholder：窄面板的卡片里这些格子不显示 */
function placeholderCell(row: HistoryRow, _index: number, column: { key?: unknown }) {
  return { class: isPlaceholderCell(row, column.key as HistoryColumnKey) ? 'is-placeholder' : '' }
}

type HistoryColumn = {
  key: HistoryColumnKey
  title: string
  width?: number
  customCell?: typeof placeholderCell
}

const showBlind = computed(() => typeFilter.value === 'all' || typeFilter.value === 'blind')
const showProject = computed(() => typeFilter.value !== 'blind')

const blindRows = computed<BlindRow[]>(() =>
  blindTasks.value.map((task) => ({ kind: 'blind' as const, key: `blind:${task.id}`, data: task })),
)
const projectRows = computed<ProjectRow[]>(() =>
  projectStore.projects.map((project) => ({ kind: 'project' as const, key: `project:${project.id}`, data: project })),
)

function rowTime(row: HistoryRow): number {
  const parsed = Date.parse(row.data.created_at)
  return Number.isNaN(parsed) ? 0 : parsed
}

/** 「全部类型」：两类记录按创建时间从新到旧混排。项目之间不比较、保持接口给的次序；
 *  每条暗标检查排到第一个不比它新的项目前面（同一时刻的暗标检查排前面）。 */
function mergeByTime(projects: ProjectRow[], blinds: BlindRow[]): HistoryRow[] {
  const pending = [...blinds].sort((a, b) => rowTime(b) - rowTime(a))
  const merged: HistoryRow[] = []
  let next = 0
  for (const project of projects) {
    while (next < pending.length && rowTime(pending[next]) >= rowTime(project)) {
      merged.push(pending[next])
      next += 1
    }
    merged.push(project)
  }
  return [...merged, ...pending.slice(next)]
}

function rowMatches(row: HistoryRow, keyword: string): boolean {
  if (row.kind === 'project') return row.data.name.toLowerCase().includes(keyword)
  return [row.data.document_name, row.data.scheme_name].some((value) =>
    (value || '').toLowerCase().includes(keyword),
  )
}

const rows = computed<HistoryRow[]>(() => {
  let result: HistoryRow[]
  if (typeFilter.value === 'blind') result = blindRows.value
  else if (typeFilter.value === 'all') result = mergeByTime(projectRows.value, blindRows.value)
  else {
    result = projectRows.value.filter((row) => (row.data.project_type || 'review') === typeFilter.value)
  }

  if (searchText.value) {
    const keyword = searchText.value.toLowerCase()
    result = result.filter((row) => rowMatches(row, keyword))
  }

  return result
})

/** 列随筛选变：只看标书检查 / 查重时与原来完全一样；出现暗标检查时多出规则名称、问题数量、批注文档三列。
 *  这时不再单列「描述」（八列放不下），项目行的描述显示在名称下面。 */
const columns = computed<HistoryColumn[]>(() => {
  const blind = showBlind.value
  const project = showProject.value
  const list: HistoryColumn[] = [{ key: 'name', title: blind ? (project ? '名称' : '文件名') : '项目名称' }]
  if (project) list.push({ key: 'project_type', title: '类型', width: 110 })
  if (project && !blind) list.push({ key: 'description', title: '描述' })
  if (blind) {
    list.push({ key: 'scheme_name', title: '规则名称', customCell: placeholderCell })
    list.push({ key: 'violation_total', title: '问题数量', width: 96, customCell: placeholderCell })
  }
  list.push({
    key: 'created_at',
    title: blind ? (project ? '创建 / 检查时间' : '检查时间') : '创建时间',
  })
  list.push({ key: 'action', title: '操作' })
  if (blind) list.push({ key: 'annotated', title: '批注文档', customCell: placeholderCell })
  return list
})

const emptyText = computed(() => (typeFilter.value === 'blind' ? '暂无暗标检查记录' : '暂无历史项目'))

function goToResults(project: Project) {
  router.push({
    name: project.project_type === 'duplicate' ? 'duplicate-results' : 'review-results',
    params: { id: project.id },
  })
}

/** 查看暗标检查的报告：进行中、失败、已取消的任务报告页各有状态区，都可以进去 */
function goToReport(task: BlindCheckTaskListItem) {
  router.push({ name: 'blind-check-report', params: { taskId: task.id } })
}

async function deleteProject(projectId: string) {
  await projectStore.deleteProject(projectId)
  message.success('项目已删除')
}
</script>

<template>
  <div class="history-view">
    <a-card class="filter-card" :bordered="false">
      <div class="filters">
        <a-input-search
          v-model:value="searchText"
          placeholder="搜索项目名称 / 文件名"
          style="width: 300px"
          allow-clear
        />
        <a-select v-model:value="typeFilter" style="width: 160px">
          <a-select-option value="all">全部类型</a-select-option>
          <a-select-option value="review">标书检查</a-select-option>
          <a-select-option value="duplicate">标书查重</a-select-option>
          <a-select-option value="blind">暗标检查</a-select-option>
        </a-select>
      </div>
    </a-card>

    <a-card class="list-card" :bordered="false">
      <!-- 有暗标检查的列时：加载中 / 取不到时重试 / 下载说明（每个单元格里的下载组件只留按钮） -->
      <div v-if="showBlind" class="list-toolbar">
        <a-alert v-if="blindError" type="error" show-icon :message="blindError">
          <template #action>
            <a-button size="small" @click="loadBlindTasks">重试</a-button>
          </template>
        </a-alert>
        <span v-else-if="blindLoading" class="blind-muted" role="status">正在加载暗标检查记录…</span>
        <p v-else class="blind-muted blind-note">
          暗标检查已完成并且发现了问题的记录，可以下载带批注的文档副本；批注文档是副本，修改请以原稿为准。
        </p>
      </div>

      <a-table
        class="history-table"
        :class="{ 'has-blind': showBlind }"
        :dataSource="rows"
        :columns="columns"
        :pagination="{ pageSize: 10 }"
        row-key="key"
      >
        <template #bodyCell="{ column, record }">
          <!-- 名称：项目名 / 待检文档的文件名；能看报告的做成链接。与暗标检查混排时，项目的描述显示在名称下面 -->
          <template v-if="column.key === 'name'">
            <span class="cell-label">{{ column.title }}</span>
            <template v-if="record.kind === 'project' && showBlind">
              <div class="cell-name">
                <a @click="goToResults(projectOf(record))" class="project-link">
                  {{ projectOf(record).name }}
                </a>
                <span v-if="projectOf(record).description" class="cell-sub">
                  {{ projectOf(record).description }}
                </span>
              </div>
            </template>
            <a
              v-else-if="record.kind === 'project'"
              @click="goToResults(projectOf(record))"
              class="project-link"
            >
              {{ projectOf(record).name }}
            </a>
            <template v-else-if="isLegacy(blindOf(record))">
              {{ blindOf(record).document_name || '—' }}
            </template>
            <a v-else @click="goToReport(blindOf(record))" class="project-link">
              {{ blindOf(record).document_name || '—' }}
            </a>
          </template>

          <template v-else-if="column.key === 'project_type'">
            <span class="cell-label">类型</span>
            <a-tag v-if="record.kind === 'blind'" color="cyan">暗标检查</a-tag>
            <a-tag v-else :color="projectOf(record).project_type === 'duplicate' ? 'purple' : 'blue'">
              {{ projectOf(record).project_type === 'duplicate' ? '标书查重' : '标书检查' }}
            </a-tag>
          </template>

          <template v-else-if="column.key === 'description'">
            <span class="cell-label">描述</span>
            <template v-if="record.kind === 'project'">{{ projectOf(record).description || '-' }}</template>
          </template>

          <!-- 规则（方案）名称：旧流程任务没有方案 -->
          <template v-else-if="column.key === 'scheme_name'">
            <span class="cell-label">规则名称</span>
            <span
              v-if="record.kind === 'blind' && isLegacy(blindOf(record))"
              class="cell-legacy"
              title="在 Word 插件里粘贴要求发起的旧版检查，没有检查方案"
            >
              旧版检查
            </span>
            <span
              v-else-if="record.kind === 'blind'"
              class="cell-ellipsis"
              :title="blindOf(record).scheme_name || ''"
            >
              {{ blindOf(record).scheme_name || '—' }}
            </span>
            <span v-else class="cell-placeholder">—</span>
          </template>

          <!-- 问题数量：与报告页同一口径。还没有逐项结果的任务显示它的状态（检查中 / 失败 / 已取消） -->
          <template v-else-if="column.key === 'violation_total'">
            <span class="cell-label">问题数量</span>
            <span
              v-if="record.kind === 'blind' && isLegacy(blindOf(record))"
              class="cell-placeholder"
              title="旧版检查不统计问题数量"
            >—</span>
            <a-tag
              v-else-if="record.kind === 'blind' && blindOf(record).violation_total === null"
              :color="taskStatusColor(blindOf(record).status)"
            >
              {{ taskStatusLabel(blindOf(record).status) }}
            </a-tag>
            <span
              v-else-if="record.kind === 'blind'"
              class="problem-count"
              :class="{ 'is-zero': blindOf(record).violation_total === 0 }"
            >
              {{ blindOf(record).violation_total }}<span class="problem-unit">处</span>
            </span>
            <span v-else class="cell-placeholder">—</span>
          </template>

          <!-- 时间：项目显示创建时间；暗标检查显示检查时间（完成时间优先） -->
          <template v-else-if="column.key === 'created_at'">
            <span class="cell-label">{{ column.title }}</span>
            <span v-if="record.kind === 'blind'" class="text-mono">{{ checkedTime(blindOf(record)) }}</span>
            <span v-else class="text-mono">
              {{ new Date(projectOf(record).created_at).toLocaleDateString() }}
            </span>
          </template>

          <!-- 操作：项目 → 结果页 / 删除；暗标检查 → 查看报告（旧流程没有网页报告） -->
          <template v-else-if="column.key === 'action'">
            <span class="cell-label">操作</span>
            <a-space v-if="record.kind === 'project'" class="cell-actions">
              <a @click="goToResults(projectOf(record))">
                {{ projectOf(record).project_type === 'duplicate' ? '查重结果' : '审查结果' }}
              </a>
              <a-divider type="vertical" />
              <a-popconfirm
                title="确定要删除此项目吗？"
                @confirm="deleteProject(projectOf(record).id)"
              >
                <a class="delete-link">删除</a>
              </a-popconfirm>
            </a-space>
            <span
              v-else-if="isLegacy(blindOf(record))"
              class="cell-placeholder"
              title="旧版检查的结果只在发起它的 Word 插件任务窗格里，没有网页报告"
            >—</span>
            <a v-else class="cell-actions" @click="goToReport(blindOf(record))">查看报告</a>
          </template>

          <!-- 批注文档：任务 20 的下载组件；项目行与旧流程任务显示占位 -->
          <template v-else-if="column.key === 'annotated'">
            <span class="cell-label">批注文档</span>
            <span
              v-if="record.kind === 'blind' && !isLegacy(blindOf(record))"
              class="cell-annotated"
            >
              <AnnotatedDocumentDownload
                :task-id="blindOf(record).id"
                :available="blindOf(record).has_annotated"
              />
            </span>
            <span
              v-else
              class="cell-placeholder"
              :title="record.kind === 'blind' ? '旧版检查没有批注文档' : ''"
            >—</span>
          </template>
        </template>

        <template #emptyText>
          <a-empty :description="emptyText" />
        </template>
      </a-table>
    </a-card>
  </div>
</template>

<style scoped>
.filter-card,
.list-card {
  border-radius: var(--r-lg);
  box-shadow: var(--shadow-md);
  margin-bottom: 24px;
}

.filters {
  display: flex;
  flex-wrap: wrap;
  gap: 12px 16px;
  align-items: center;
}

.project-link {
  color: var(--blue);
  font-weight: 500;
  transition: color 0.2s ease;
}

.project-link:hover {
  opacity: 0.8;
}

.delete-link {
  color: var(--red);
  transition: color 0.2s ease;
}

.delete-link:hover {
  opacity: 0.8;
}

/* ---- 暗标检查的列 ---- */
.list-toolbar {
  margin-bottom: 12px;
}

.blind-muted {
  color: var(--muted);
  font-size: 13px;
}

.blind-note {
  margin: 0;
  line-height: 1.6;
}

/* 字段名：桌面不显示（表头里有）；窄面板的卡片里显示在值的前面 */
.cell-label {
  display: none;
}

.cell-placeholder,
.cell-legacy {
  color: var(--muted);
}

.cell-ellipsis {
  display: inline-block;
  /* 1280 宽的屏幕上「全部类型」有 7 列：方案名称最多占这么多，再长省略（悬停看全名），把宽度留给文件名 */
  max-width: 150px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  vertical-align: bottom;
}

/* 与暗标检查混排时列多：单元格左右留白收窄，操作与时间不折行，方案名称过长省略 */
.history-table.has-blind :deep(.ant-table-thead > tr > th),
.history-table.has-blind :deep(.ant-table-tbody > tr > td) {
  padding-inline: 12px;
}

.history-table.has-blind :deep(.text-mono),
.cell-actions {
  white-space: nowrap;
}

/* 名称下面的一行描述（与暗标检查混排时项目行不再单列「描述」） */
.cell-name {
  display: flex;
  flex-direction: column;
}

.cell-sub {
  color: var(--muted);
  font-size: 12px;
  line-height: 1.5;
}

.problem-count {
  color: var(--red);
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.problem-count.is-zero {
  color: var(--green);
  font-weight: 400;
}

.problem-unit {
  margin-left: 4px;
  color: var(--sub);
  font-size: 12px;
  font-weight: 400;
}

/* 表格里的下载组件只留按钮：副本提示与「什么时候能下载」在表格上方统一说一次；
   点过之后的反馈（已下载… / 出错）仍然显示在单元格里 */
.cell-annotated :deep(.download-notice),
.cell-annotated :deep(.download-hint) {
  display: none;
}

/* ---- 窄面板（≤767px，如插件面板）：筛选控件各占一行；表头收起，每条记录摊成一张小卡 ---- */
@media (max-width: 767px) {
  .filter-card,
  .list-card {
    margin-bottom: 16px;
  }

  .filters {
    align-items: stretch;
  }

  .filters :deep(.ant-input-search),
  .filters :deep(.ant-select) {
    width: 100% !important;
  }

  .history-table :deep(.ant-table-thead) {
    display: none;
  }

  /* 表格本身也改成块级：否则表体仍按内容收窄，小卡只有一半宽 */
  .history-table :deep(table),
  .history-table :deep(.ant-table-tbody) {
    display: block;
    width: 100%;
  }

  .history-table :deep(.ant-table-tbody > tr.ant-table-row) {
    display: block;
    margin-bottom: 12px;
    padding: 12px 14px;
    border: 1px solid #f0f0f0;
    border-radius: var(--r-lg);
    background: #fff;
  }

  .history-table :deep(.ant-table-tbody > tr.ant-table-row > td) {
    display: grid;
    grid-template-columns: 7em minmax(0, 1fr);
    gap: 8px;
    padding: 3px 0;
    border-bottom: 0;
    background: transparent;
    white-space: normal;
    overflow-wrap: anywhere;
  }

  /* 只有占位的单元格不占地方：项目行在暗标检查的列上 */
  .history-table :deep(.ant-table-tbody > tr.ant-table-row > td.is-placeholder) {
    display: none;
  }

  /* 类型标签按内容宽，不撑满整行 */
  .history-table :deep(.ant-table-tbody > tr.ant-table-row > td > .ant-tag) {
    justify-self: start;
  }

  .cell-label {
    display: block;
    color: var(--muted);
  }

  .cell-ellipsis {
    max-width: 100%;
  }
}
</style>
