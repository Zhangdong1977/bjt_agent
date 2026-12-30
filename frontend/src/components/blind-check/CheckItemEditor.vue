<script setup lang="ts">
/**
 * 暗标检查（方案化流程）· 检查项编辑器（任务 05）：三种来源（官方方案 / 粘贴要求 / 上传要求文档）
 * 落到的同一张可编辑列表。
 *
 * - v-model 是提交形态 CheckItemInput[]（只带要求原文 raw），可以直接交给 DocumentUploadStart 发起。
 *   机器值与展示串只由服务端算：每次改动后调 POST /api/blind-check/scheme/validate（防抖），
 *   用返回的 display / warnings / errors 刷新对应的那一行；
 * - 增（从检测项目录里选）/ 删 / 改要求 / 改补充说明 / 启用停用；取值无法识别时那一行即时标红并说明怎么改；
 * - 检查项不分等级：不符合任一项即属废标情形，这里不选等级、不显示等级，提交的形态里也没有等级；
 * - 互相矛盾的检查项（如「不允许设置页码」与「页码对齐方式」，任务 11）：互斥表在服务端，校验结果里的
 *   conflicts 在相关的两行旁边提示「为什么冲突、建议怎么办」，可以一键按建议停用；只是提示，不阻止发起；
 * - 每项显示「能否自动检查」= 检测项目录里这一项的判定方式，以及规范化后的结果会不会真的检查；
 * - 没解析成检查项的原句与整体说明原样列出，不带过；
 * - v-model:valid：没有校验错误、也不在校验中（父组件据此决定能不能发起检查）。
 *
 * 不接路由；装进页面壳在任务 08。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { apiErrorText } from "@/utils/apiError";
import {
  SUPPORT_MODE_LABELS,
  getBlindCheckSchemeCatalog,
  validateBlindCheckSchemeItems,
} from "@/api/blindCheckScheme";
import type {
  CheckItem,
  CheckItemInput,
  CheckItemSource,
  SchemeCatalogGroup,
  SchemeCatalogItem,
  SchemeConflict,
  SchemeSourceKind,
  UnparsedSentence,
} from "@/api/blindCheckScheme";

const props = withDefaults(
  defineProps<{
    /** 新添加的检查项记在哪种来源名下 */
    sourceKind: SchemeSourceKind;
    /** 粘贴解析时没成检查项的原句：原样列出，不带过 */
    unparsed?: UnparsedSentence[];
    /** 解析结果里的整体说明 */
    notes?: string[];
    /** 父组件要求整体不可操作（例如正在发起检查） */
    disabled?: boolean;
  }>(),
  { unparsed: () => [], notes: () => [], disabled: false },
);

/** 检查项（提交形态：只带要求原文 raw，不带机器值） */
const items = defineModel<CheckItemInput[]>({ required: true });
/** 没有校验错误、也不在校验中 */
const valid = defineModel<boolean>("valid", { default: false });

// ---------------------------------------------------------------------------
// 编辑行：取值与备注按文字编辑，发出去时空串转成 null
// ---------------------------------------------------------------------------

interface EditableItem {
  group_key: string;
  item_key: string;
  raw: string;
  note: string;
  enabled: boolean;
  source: CheckItemSource;
}

interface Row {
  id: number;
  input: EditableItem;
}

const VALIDATE_DEBOUNCE_MS = 400;

const trimmed = (value: string | null | undefined): string => (value ?? "").trim();

function fromInput(item: CheckItemInput): EditableItem {
  return {
    group_key: item.group_key,
    item_key: item.item_key,
    raw: item.raw ?? "",
    note: item.note ?? "",
    enabled: item.enabled ?? true,
    source: { ...item.source },
  };
}

function toInput(input: EditableItem): CheckItemInput {
  return { ...input, raw: trimmed(input.raw) || null, note: trimmed(input.note) || null };
}

function sameItem(item: CheckItemInput, input: EditableItem): boolean {
  const source = item.source;
  return (
    item.group_key === input.group_key
    && item.item_key === input.item_key
    && trimmed(item.raw) === trimmed(input.raw)
    && trimmed(item.note) === trimmed(input.note)
    && (item.enabled ?? true) === input.enabled
    && source?.kind === input.source.kind
    && (source?.scheme_id ?? null) === (input.source.scheme_id ?? null)
    && (source?.quote ?? null) === (input.source.quote ?? null)
    && (source?.where ?? null) === (input.source.where ?? null)
  );
}

let nextId = 1;
const rows = ref<Row[]>([]);
// 父组件换了一批检查项时的重建：重建本身不算用户编辑，不往回发
let rebuilding = false;

function emitRows(): void {
  items.value = rows.value.map((row) => toInput(row.input));
}

/** 按矛盾提示里的建议停用一项（提示旁的按钮）；停用后重新校验，提示随之消失 */
function disableRow(rowId: number | null): void {
  if (rowId === null) return;
  const row = rows.value.find((candidate) => candidate.id === rowId);
  if (row) row.input.enabled = false;
}

function removeRow(row: Row): void {
  rows.value = rows.value.filter((candidate) => candidate !== row);
}

// ---------------------------------------------------------------------------
// 校验：服务端规范化（纯计算），结果按编辑行的 id 记
// ---------------------------------------------------------------------------

const validating = ref(false);
const validateError = ref("");
/** row id → 规范化通过的检查项（取展示串与提示） */
const checked = ref<Record<number, CheckItem>>({});
/** row id → 没通过的原因 */
const rowErrors = ref<Record<number, string>>({});
/** row id → 涉及这一行的矛盾提示 */
const conflictHints = ref<Record<number, ConflictHint[]>>({});
/** 这一轮校验报出的矛盾项对数（每一对在两行旁边各显示一次） */
const conflictCount = ref(0);
let sequence = 0;
let timer: ReturnType<typeof setTimeout> | undefined;

/** 发去校验时的一行：编辑行的 id 与它提交出去的形态 */
interface ValidationRow {
  id: number;
  item: CheckItemInput;
}

/** 一行旁边的一条矛盾提示：另一项在哪一行、服务端的说明、按建议该停用哪一行 */
interface ConflictHint {
  otherRowId: number;
  otherTitle: string;
  message: string;
  /** 建议停用的那一行的 id；null = 两项只能留一个，由用户定 */
  disableRowId: number | null;
}

/** 服务端的矛盾项（按提交的下标）→ 每一行各看一条：另一项是谁、建议停用哪一行 */
function conflictHintsFor(snapshot: ValidationRow[], conflicts: SchemeConflict[]): Record<number, ConflictHint[]> {
  const hints: Record<number, ConflictHint[]> = {};
  conflicts.forEach((conflict) => {
    const first = snapshot[conflict.index_a];
    const second = snapshot[conflict.index_b];
    // 下标指不到行（不该发生）就不显示这一条：指错了行的提示比不提示更糟
    if (!first || !second) return;
    const disableRowId = conflict.disable_index === null ? null : (snapshot[conflict.disable_index]?.id ?? null);
    const add = (rowId: number, otherRowId: number, otherTitle: string): void => {
      hints[rowId] = [...(hints[rowId] ?? []), { otherRowId, otherTitle, message: conflict.message, disableRowId }];
    };
    add(first.id, second.id, titleOf(second.item));
    add(second.id, first.id, titleOf(first.item));
  });
  return hints;
}

function scheduleValidate(immediate: boolean): void {
  if (timer !== undefined) clearTimeout(timer);
  // 之前发出的请求一律作废：结果对应的是改动前的内容
  sequence += 1;
  valid.value = false;
  validating.value = rows.value.length > 0;
  timer = setTimeout(() => {
    timer = undefined;
    void runValidate();
  }, immediate ? 0 : VALIDATE_DEBOUNCE_MS);
}

async function runValidate(): Promise<void> {
  const snapshot = rows.value.map((row): ValidationRow => ({ id: row.id, item: toInput(row.input) }));
  if (!snapshot.length) {
    checked.value = {};
    rowErrors.value = {};
    conflictHints.value = {};
    conflictCount.value = 0;
    validateError.value = "";
    validating.value = false;
    valid.value = true;
    return;
  }
  const requestId = sequence;
  try {
    const response = await validateBlindCheckSchemeItems(snapshot.map((entry) => entry.item));
    if (requestId !== sequence) return;
    // 通过的检查项保持提交顺序、不含没通过的那几条：按下标跳着对回去
    const errorAt = new Map(response.errors.map((error): [number, string] => [error.index, error.message]));
    const passed: Record<number, CheckItem> = {};
    const failures: Record<number, string> = {};
    let cursor = 0;
    snapshot.forEach((entry, index) => {
      const failure = errorAt.get(index);
      if (failure !== undefined) {
        failures[entry.id] = failure;
        return;
      }
      const passedItem = response.items[cursor];
      cursor += 1;
      if (passedItem) passed[entry.id] = passedItem;
    });
    checked.value = passed;
    rowErrors.value = failures;
    // 矛盾项只是提示，不影响能不能发起；旧版服务端不返回 conflicts，按没有处理
    const conflicts = response.conflicts ?? [];
    conflictHints.value = conflictHintsFor(snapshot, conflicts);
    conflictCount.value = conflicts.length;
    validateError.value = "";
    valid.value = response.errors.length === 0;
  } catch (err) {
    if (requestId !== sequence) return;
    checked.value = {};
    rowErrors.value = {};
    conflictHints.value = {};
    conflictCount.value = 0;
    validateError.value = apiErrorText(err) || "检查项校验失败，请稍后重试";
    valid.value = false;
  } finally {
    if (requestId === sequence) validating.value = false;
  }
}

// 两个方向的同步：父组件换了检查项 → 重建编辑行；用户编辑 → 发回父组件并重新校验。
// （放在校验状态之后：items 的侦听器是 immediate 的，组件一建立就会跑到下面的代码）
watch(
  items,
  (current) => {
    // 父组件换了另一批检查项（新的解析结果 / 官方方案）或就地改了数组：按它重建编辑行。
    // 自己刚发出去的那份（内容与编辑行一致）不用动。
    if (current.length === rows.value.length && current.every((item, index) => sameItem(item, rows.value[index].input))) {
      return;
    }
    rebuilding = true;
    try {
      rows.value = current.map((item) => ({ id: nextId++, input: fromInput(item) }));
    } finally {
      rebuilding = false;
    }
    checked.value = {};
    rowErrors.value = {};
    conflictHints.value = {};
    conflictCount.value = 0;
    scheduleValidate(true);
  },
  { deep: true, immediate: true },
);

watch(
  rows,
  () => {
    if (rebuilding) return;
    emitRows();
    scheduleValidate(false);
  },
  { deep: true, flush: "sync" },
);

// ---------------------------------------------------------------------------
// 检测项目录：名称、「能否自动检查」、取值写法提示、「添加检查项」的选项
// ---------------------------------------------------------------------------

const catalog = ref<SchemeCatalogGroup[]>([]);
const catalogError = ref("");

const catalogIndex = computed(() => {
  const index = new Map<string, SchemeCatalogItem>();
  catalog.value.forEach((group) => {
    group.items.forEach((entry) => index.set(`${group.key}/${entry.item_key}`, entry));
  });
  return index;
});

function entryOf(input: { group_key: string; item_key: string }): SchemeCatalogItem | undefined {
  return catalogIndex.value.get(`${input.group_key}/${input.item_key}`);
}

function titleOf(input: { group_key: string; item_key: string }): string {
  const entry = entryOf(input);
  return entry ? `${entry.group_label} · ${entry.label}` : `${input.group_key} · ${input.item_key}`;
}

/** 「能否自动检查」：检测项目录里这一项的判定方式 */
function supportLabel(input: { group_key: string; item_key: string }): string {
  const entry = entryOf(input);
  if (!entry || !(entry.support_mode in SUPPORT_MODE_LABELS)) return "判定方式未知";
  return SUPPORT_MODE_LABELS[entry.support_mode];
}

function supportHint(input: { group_key: string; item_key: string }): string {
  const entry = entryOf(input);
  return entry?.help || "";
}

/** 规范化结果旁边的那句说明：这一项会不会真的检查、按什么检查（口径与服务端检查引擎一致） */
function normalizedText(row: Row): string {
  const result = checked.value[row.id];
  if (!result) return "";
  if (!row.input.enabled) return "已停用，不会检查";
  if (result.value === null) {
    // 「同正文」这类继承：取值在检查时按被继承的那一项解析（任务 15）
    return result.inherit_from?.length ? `按「${result.display}」检查` : "要求未设置，不会检查";
  }
  // 开关项为「否」= 不检查；「该级不得加粗」这类取值为 false 的不是开关项，照常显示
  if (result.value === false && entryOf(row.input)?.field_type === "check") return "开关为「否」，不会检查";
  return `按「${result.display || "未设置"}」检查`;
}

/** 取值输入框的候选：开关项给「是 / 否」，枚举项给选项名（服务端按选项名也认） */
function rawOptions(input: { group_key: string; item_key: string }): { value: string }[] {
  const entry = entryOf(input);
  if (!entry) return [];
  if (entry.field_type === "check") return [{ value: "是" }, { value: "否" }];
  return (entry.options ?? []).map((option) => ({ value: option.label }));
}

function rawPlaceholder(input: { group_key: string; item_key: string }): string {
  const entry = entryOf(input);
  if (!entry) return "按要求原文填写";
  const hint = inputHint(entry);
  return entry.unit ? `${hint}（单位：${entry.unit}）` : hint;
}

/** 取值怎么写（与采集指南 §5.4 的写法约定一致） */
function inputHint(entry: SchemeCatalogItem): string {
  const key = entry.item_key;
  const type = entry.field_type ?? "";
  if (type === "check") return "是 / 否";
  if (type === "font") return "字体名，多个用顿号分隔，如：宋体、黑体";
  if (type === "textarea") return "按要求原文填写";
  if (key.endsWith("line_spacing") || key.endsWith("line_spacing_pt")) return "如：固定值25磅 / 1.5倍 / 单倍行距";
  if (key === "size_half_points" || key.endsWith("_size")) return "如：小四 / 12磅";
  if (entry.options?.length) return "从选项里选，或按要求原文写";
  return "数字";
}

// ---------------------------------------------------------------------------
// 添加检查项
// ---------------------------------------------------------------------------

const adding = ref(false);
const addGroupKey = ref<string | undefined>(undefined);
const addItemKey = ref<string | undefined>(undefined);
const addRaw = ref("");
const addError = ref("");

const groupOptions = computed(() => catalog.value.map((group) => ({ value: group.key, label: group.label })));
const takenKeys = computed(
  () => new Set(rows.value.map((row) => `${row.input.group_key}/${row.input.item_key}`)),
);
/** 已在列表里的检测项不再给选：同一个检测项只留一条要求 */
const itemOptions = computed(() => {
  const group = catalog.value.find((candidate) => candidate.key === addGroupKey.value);
  return (group?.items ?? [])
    .filter((entry) => !takenKeys.value.has(`${entry.group_key}/${entry.item_key}`))
    .map((entry) => ({
      value: entry.item_key,
      label: entry.aliases?.length ? `${entry.label}（${entry.aliases.join("、")}）` : entry.label,
    }));
});
const addEntry = computed(() =>
  addItemKey.value ? catalogIndex.value.get(`${addGroupKey.value ?? ""}/${addItemKey.value}`) : undefined,
);
const addRawOptions = computed(() => (addEntry.value ? rawOptions(addEntry.value) : []));
const addPlaceholder = computed(() => (addEntry.value ? rawPlaceholder(addEntry.value) : "先选检测项"));

function resetAddForm(): void {
  addGroupKey.value = undefined;
  addItemKey.value = undefined;
  addRaw.value = "";
  addError.value = "";
}

function startAdd(): void {
  resetAddForm();
  adding.value = true;
}

function confirmAdd(): void {
  const entry = addEntry.value;
  if (!entry) {
    addError.value = "请先选择检测项";
    return;
  }
  rows.value = [
    ...rows.value,
    {
      id: nextId++,
      input: fromInput({
        group_key: entry.group_key,
        item_key: entry.item_key,
        raw: addRaw.value.trim() || null,
        enabled: true,
        source: { kind: props.sourceKind },
      }),
    },
  ];
  adding.value = false;
}

onMounted(async () => {
  // 一开始就是空列表：没有校验错误（能不能发起由「至少启用一项」把门）
  if (!rows.value.length) scheduleValidate(true);
  try {
    catalog.value = (await getBlindCheckSchemeCatalog()).groups;
  } catch (err) {
    // 目录读不到时已有的检查项照样能编辑（校验在服务端），只是不能添加
    catalogError.value = apiErrorText(err) || "检测项目录加载失败，暂时不能添加检查项";
  }
});

onBeforeUnmount(() => {
  if (timer !== undefined) clearTimeout(timer);
  sequence += 1;
});

// ---------------------------------------------------------------------------
// 汇总
// ---------------------------------------------------------------------------

const enabledCount = computed(() => rows.value.filter((row) => row.input.enabled).length);
const errorCount = computed(() => Object.keys(rowErrors.value).length);
const statusText = computed(() => {
  if (!rows.value.length) return "";
  if (validating.value) return "正在校验要求取值…";
  if (errorCount.value) return `${errorCount.value} 项的要求无法识别，发起检查前请修改或删除`;
  if (conflictCount.value) {
    return `要求均已通过校验；有 ${conflictCount.value} 对检查项互相矛盾，不阻止发起，建议先核对`;
  }
  return "要求均已通过校验";
});
const statusTone = computed(() => {
  if (validating.value) return "";
  if (errorCount.value) return "has-error";
  return conflictCount.value ? "has-conflict" : "";
});
</script>

<template>
  <div class="check-item-editor">
    <div class="editor-head">
      <span class="editor-title">检查项</span>
      <span v-if="rows.length" class="editor-count">
        共 {{ rows.length }} 项，启用 {{ enabledCount }} 项
      </span>
      <a-button
        class="add-button"
        size="small"
        :disabled="disabled || adding || !catalog.length"
        @click="startAdd"
      >
        添加检查项
      </a-button>
    </div>
    <p v-if="catalogError" class="catalog-error">{{ catalogError }}</p>

    <div v-if="adding" class="add-panel">
      <a-select
        v-model:value="addGroupKey"
        class="add-group"
        placeholder="分组"
        :options="groupOptions"
        @change="addItemKey = undefined"
      />
      <a-select
        v-model:value="addItemKey"
        class="add-item"
        show-search
        option-filter-prop="label"
        placeholder="检测项"
        :options="itemOptions"
      />
      <a-auto-complete
        v-if="addRawOptions.length"
        v-model:value="addRaw"
        class="add-raw"
        allow-clear
        :options="addRawOptions"
        :placeholder="addPlaceholder"
      />
      <a-input
        v-else
        v-model:value="addRaw"
        class="add-raw"
        :maxlength="1000"
        :placeholder="addPlaceholder"
        @press-enter="confirmAdd"
      />
      <a-button type="primary" size="small" @click="confirmAdd">加入</a-button>
      <a-button size="small" @click="adding = false">取消</a-button>
      <span v-if="addError" class="add-error">{{ addError }}</span>
    </div>

    <p v-if="statusText" class="status-line" :class="statusTone">{{ statusText }}</p>
    <a-alert v-if="validateError" type="error" show-icon :message="validateError" />

    <a-empty v-if="!rows.length" description="还没有检查项：粘贴要求后解析，或点「添加检查项」" />

    <ul v-else class="item-list">
      <li
        v-for="row in rows"
        :key="row.id"
        class="item-row"
        :class="{
          'is-off': !row.input.enabled,
          'has-error': rowErrors[row.id],
          'has-conflict': !rowErrors[row.id] && conflictHints[row.id]?.length,
        }"
      >
        <div class="row-head">
          <a-switch
            v-model:checked="row.input.enabled"
            size="small"
            :disabled="disabled"
            aria-label="启用这一项"
          />
          <span class="item-title">{{ titleOf(row.input) }}</span>
          <a-tag class="mode-tag" :title="supportHint(row.input)">{{ supportLabel(row.input) }}</a-tag>
          <a-popconfirm title="删除这一项？" ok-text="删除" cancel-text="取消" :disabled="disabled" @confirm="removeRow(row)">
            <a-button class="remove-button" type="link" size="small" danger :disabled="disabled">删除</a-button>
          </a-popconfirm>
        </div>

        <div class="row-body">
          <div class="raw-line">
            <span class="field-label">要求</span>
            <a-auto-complete
              v-if="rawOptions(row.input).length"
              v-model:value="row.input.raw"
              class="raw-input"
              allow-clear
              :disabled="disabled || !row.input.enabled"
              :options="rawOptions(row.input)"
              :placeholder="rawPlaceholder(row.input)"
            />
            <a-input
              v-else
              v-model:value="row.input.raw"
              class="raw-input"
              :maxlength="1000"
              :disabled="disabled || !row.input.enabled"
              :placeholder="rawPlaceholder(row.input)"
            />
            <span v-if="checked[row.id]" class="normalized">{{ normalizedText(row) }}</span>
          </div>
          <div class="note-line">
            <span class="field-label">备注</span>
            <a-input
              v-model:value="row.input.note"
              size="small"
              :maxlength="500"
              :disabled="disabled"
              placeholder="补充说明（如：图形、表格除外），不参与判定"
            />
          </div>

          <div v-if="row.input.source.quote" class="source-line">
            出处<template v-if="row.input.source.where">（{{ row.input.source.where }}）</template>：「{{ row.input.source.quote }}」
          </div>

          <ul v-if="checked[row.id]?.warnings?.length" class="warning-list">
            <li v-for="(warning, warningIndex) in checked[row.id].warnings" :key="warningIndex">{{ warning }}</li>
          </ul>
          <p v-if="rowErrors[row.id]" class="row-error">{{ rowErrors[row.id] }}</p>

          <ul v-if="conflictHints[row.id]?.length" class="conflict-list">
            <li v-for="hint in conflictHints[row.id]" :key="hint.otherRowId">
              <span class="conflict-text">与「{{ hint.otherTitle }}」不能同时生效。{{ hint.message }}</span>
              <a-button
                v-if="hint.disableRowId !== null"
                class="conflict-action"
                type="link"
                size="small"
                :disabled="disabled"
                @click="disableRow(hint.disableRowId)"
              >
                {{ hint.disableRowId === row.id ? "按建议停用本项" : `按建议停用「${hint.otherTitle}」` }}
              </a-button>
            </li>
          </ul>
        </div>
      </li>
    </ul>

    <section v-if="unparsed.length" class="unparsed-section">
      <h4 class="section-title">未解析的原句（{{ unparsed.length }}）</h4>
      <p class="section-hint">这些句子没有变成检查项。确实是暗标要求的，可以点「添加检查项」手动加上。</p>
      <ul class="unparsed-list">
        <li v-for="(sentence, index) in unparsed" :key="index">
          <span class="unparsed-text">
            <span v-if="sentence.where" class="where">{{ sentence.where }}</span>{{ sentence.text }}
          </span>
          <span v-if="sentence.reason" class="reason">{{ sentence.reason }}</span>
        </li>
      </ul>
    </section>

    <ul v-if="notes.length" class="notes">
      <li v-for="(note, index) in notes" :key="index">{{ note }}</li>
    </ul>
  </div>
</template>

<style scoped>
.check-item-editor {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
}

.editor-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.75rem;
}

.editor-title {
  font-weight: 500;
  color: var(--text);
}

.editor-count {
  font-size: 0.85rem;
  color: var(--muted);
}

.add-button {
  margin-left: auto;
}

.catalog-error,
.status-line,
.add-error,
.section-hint {
  margin: 0;
  font-size: 0.85rem;
  color: var(--muted);
}

.catalog-error,
.add-error {
  color: var(--red);
}

.status-line.has-error {
  color: var(--red);
}

.status-line.has-conflict {
  color: var(--amber);
}

.add-panel {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.5rem;
  padding: 0.75rem;
  border: 1px dashed var(--line2);
  border-radius: var(--r);
  background: var(--bg2);
}

.add-group {
  width: 9rem;
}

.add-item {
  min-width: 16rem;
  flex: 1;
}

.add-raw {
  min-width: 12rem;
  flex: 1;
}

.item-list {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.item-row {
  padding: 0.6rem 0.85rem;
  border: 1px solid var(--line);
  border-radius: var(--r);
  background: var(--bg1);
}

.item-row.is-off {
  opacity: 0.6;
}

.item-row.has-error {
  border-color: var(--red);
}

/* 与别的检查项矛盾：只是提示，用琥珀色，与「取值无法识别」的红色区分 */
.item-row.has-conflict {
  border-color: var(--amber);
}

.row-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.5rem;
}

.item-title {
  font-weight: 500;
  color: var(--text);
}

.mode-tag {
  margin-inline-end: 0;
}

.remove-button {
  margin-inline-start: auto;
}

.row-body {
  display: flex;
  flex-direction: column;
  gap: 0.35rem;
  margin-top: 0.4rem;
  padding-left: 1.75rem;
}

.raw-line,
.note-line {
  display: flex;
  align-items: center;
  gap: 0.5rem;
}

.field-label {
  flex-shrink: 0;
  width: 2.5rem;
  font-size: 0.85rem;
  color: var(--muted);
}

.raw-input {
  flex: 1;
}

.normalized {
  flex-shrink: 0;
  font-size: 0.85rem;
  color: var(--sub);
}

.source-line {
  display: flex;
  flex-direction: column;
  gap: 0.15rem;
  font-size: 0.8rem;
  color: var(--muted);
  word-break: break-all;
}

.warning-list {
  margin: 0;
  padding-left: 1rem;
  font-size: 0.8rem;
  color: var(--amber);
}

.row-error {
  margin: 0;
  font-size: 0.85rem;
  color: var(--red);
}

.conflict-list {
  margin: 0;
  padding-left: 1rem;
  font-size: 0.8rem;
  color: var(--amber);
}

.conflict-list li {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 0.25rem;
}

.conflict-text {
  flex: 1;
  min-width: 12rem;
}

.conflict-action {
  padding: 0;
  height: auto;
  line-height: inherit;
  font-size: inherit;
}

.unparsed-section {
  padding-top: 0.5rem;
  border-top: 1px solid var(--line);
}

.section-title {
  margin: 0 0 0.25rem;
  font-size: 0.9rem;
  font-weight: 500;
  color: var(--text);
}

.unparsed-list {
  display: flex;
  flex-direction: column;
  gap: 0.35rem;
  margin: 0.5rem 0 0;
  padding: 0;
  list-style: none;
}

.unparsed-list li {
  display: flex;
  flex-direction: column;
  gap: 0.1rem;
  padding: 0.4rem 0.6rem;
  border-radius: var(--r-sm);
  background: var(--bg2);
}

.unparsed-text {
  color: var(--text);
  word-break: break-all;
}

.where {
  margin-right: 0.4rem;
  font-size: 0.8rem;
  color: var(--muted);
}

.reason {
  font-size: 0.8rem;
  color: var(--muted);
}

.notes {
  margin: 0;
  padding-left: 1.1rem;
  font-size: 0.85rem;
  color: var(--muted);
}
</style>
