<script setup lang="ts">
/**
 * 暗标检查（方案化流程）页面壳（任务 06 搭壳，任务 08 装配第一步）。
 *
 * 第一步「检查方案」：三种来源（粘贴要求 / 上传要求文档 / 官方方案）的产出汇到同一个检查项编辑器
 * （CheckItemEditor），编辑器的产出接到下面六个 ref，再交给第二步的 DocumentUploadStart 发起；
 * 发起成功后跳到报告页（/home/blind-check/:taskId）看进度与报告。
 *
 * - 切换来源：编辑器里已有检查项时先让用户确认，确认后清空旧项再切——不同来源的检查项不混在一个方案里
 *   （发起时的 source_kind 只有一个）；
 * - 检查项进编辑器：编辑器里已有检查项（包括用户手动添加、改过的）时先确认再替换；
 * - 方案名称：粘贴 / 上传默认留空（发起时用待检文档的文件名），官方方案默认用方案标题，用户可以改；
 *   改过之后换一批检查项也不覆盖它；
 * - 检查项的机器值不在这里算：页面只提交要求原文 raw，服务端规范化。
 */
import { computed, ref } from "vue";
import { Modal, message } from "ant-design-vue";
import { useRouter } from "vue-router";
import DocumentUploadStart from "@/components/blind-check/DocumentUploadStart.vue";
import CheckItemEditor from "@/components/blind-check/CheckItemEditor.vue";
import OfficialSchemePicker from "@/components/blind-check/OfficialSchemePicker.vue";
import RequirementDocUpload from "@/components/blind-check/RequirementDocUpload.vue";
import RequirementPasteBox from "@/components/blind-check/RequirementPasteBox.vue";
import type { BlindCheckTask } from "@/api/blindCheck";
import type {
  CheckItemInput,
  SchemeDocumentParseResponse,
  SchemeParseResponse,
  SchemeSourceKind,
  UnparsedSentence,
} from "@/api/blindCheckScheme";

// ---- 接入位的数据：以下六项由检查项编辑器产出 ----
/** 确认过的检查项（只带 raw，不带机器值） */
const items = ref<CheckItemInput[]>([]);
/** 方案名称：粘贴 / 上传默认留空（发起时用待检文档的文件名），官方方案默认用方案标题；用户可以改 */
const schemeName = ref("");
const sourceKind = ref<SchemeSourceKind>("paste");
const officialSchemeId = ref<string | null>(null);
/** 粘贴 / 上传要求：用户确认时所依据的要求原文 */
const requirementText = ref<string | null>(null);
/** 编辑器还在解析 / 校验时锁住发起：编辑器里有检查项、但还没通过校验（校验中或有无法识别的要求） */
const editorValid = ref(false);
const editorBusy = computed(() => items.value.length > 0 && !editorValid.value);
/** 用户改过方案名称：之后再换一批检查项也不把它覆盖回来源的默认名（切换来源时才复位） */
const nameTouched = ref(false);

/** 没解析成检查项的原句与整体说明：原样交给编辑器列出，不带过 */
const unparsed = ref<UnparsedSentence[]>([]);
const notes = ref<string[]>([]);
/** 两个来源组件各自的要求原文（留在页面壳里，切换来源不丢） */
const pasteText = ref("");
const uploadText = ref("");

const router = useRouter();

const SOURCE_TABS: { key: SchemeSourceKind; label: string }[] = [
  { key: "paste", label: "粘贴要求" },
  { key: "upload", label: "上传要求文档" },
  { key: "official", label: "官方方案" },
];

function sourceLabel(kind: SchemeSourceKind): string {
  return SOURCE_TABS.find((tab) => tab.key === kind)?.label ?? kind;
}

/** 清掉一个来源留下的全部产出 */
function clearScheme(): void {
  items.value = [];
  unparsed.value = [];
  notes.value = [];
  schemeName.value = "";
  officialSchemeId.value = null;
  requirementText.value = null;
  nameTouched.value = false;
}

function switchSource(target: SchemeSourceKind): void {
  if (target === sourceKind.value) return;
  if (!items.value.length) {
    applySource(target);
    return;
  }
  Modal.confirm({
    title: "切换来源会清空现有的检查项",
    content: `检查项列表里已有 ${items.value.length} 个检查项，切换到「${sourceLabel(target)}」后会先清空它们。要切换吗？`,
    okText: "切换并清空",
    cancelText: "留在这里",
    onOk: () => applySource(target),
  });
}

function applySource(target: SchemeSourceKind): void {
  sourceKind.value = target;
  clearScheme();
}

/** 一批检查项 → 提交形态（只留约定里的字段，机器值与展示串不带进编辑器）。解析结果是完整形态 CheckItem，官方方案给的是提交形态，两者都能进 */
function toInputs(result: { items: CheckItemInput[] }): CheckItemInput[] {
  return result.items.map((item) => ({
    group_key: item.group_key,
    item_key: item.item_key,
    raw: item.raw ?? null,
    note: item.note ?? null,
    enabled: item.enabled ?? true,
    source: item.source,
  }));
}

/**
 * 一批检查项进编辑器。列表里已经有检查项（手动添加过、上一批之后改过）时先确认再替换。
 * meta 是这一批的「附件」：要求原文（粘贴 / 上传）与方案名、官方方案 id（官方方案）；
 * describe 用在替换确认框里（标题 + 这一批有几个检查项的说法）
 */
function replaceItems(
  result: { items: CheckItemInput[]; unparsed: UnparsedSentence[]; notes?: string[] },
  meta: { text: string | null; schemeName?: string; schemeId?: string | null },
  describe: { title: string; count: string },
): void {
  const commit = () => {
    items.value = toInputs(result);
    unparsed.value = result.unparsed;
    notes.value = result.notes ?? [];
    // 用户确认这批检查项时所依据的要求原文：发起检查时随检查项一起提交
    requirementText.value = meta.text;
    officialSchemeId.value = meta.schemeId ?? null;
    // 用户没改过方案名称时才换成这一批的默认名（粘贴 / 上传留空 = 用待检文档的文件名）
    if (!nameTouched.value) schemeName.value = meta.schemeName ?? "";
  };
  if (!items.value.length) {
    commit();
    return;
  }
  Modal.confirm({
    title: `用${describe.title}替换现有的检查项？`,
    content: `${describe.count}，会替换列表里现有的 ${items.value.length} 个（包括改过的内容）。`,
    okText: "替换",
    cancelText: "保留现有检查项",
    onOk: commit,
    onCancel: () => message.info("已保留现有的检查项"),
  });
}

function parsedDescribe(result: { items: unknown[] }): { title: string; count: string } {
  return { title: "新解析出的检查项", count: `这次解析出 ${result.items.length} 个检查项` };
}

function onPasteParsed(result: SchemeParseResponse): void {
  replaceItems(result, { text: pasteText.value.trim() || null }, parsedDescribe(result));
}

function onUploadParsed(result: SchemeDocumentParseResponse): void {
  replaceItems(result, { text: result.requirement_text || null }, parsedDescribe(result));
}

/** 官方方案：用户在选择器里点了「使用这个方案」。检查项已是提交形态，方案名默认用方案标题 */
function onOfficialSelected(payload: { items: CheckItemInput[]; schemeName: string; schemeId: string }): void {
  replaceItems(
    { items: payload.items, unparsed: [], notes: [] },
    { text: null, schemeName: payload.schemeName, schemeId: payload.schemeId },
    { title: "这个方案的检查项", count: `这个方案有 ${payload.items.length} 个检查项` },
  );
}

/** 官方方案：用户点了「不使用官方方案」——回到粘贴要求，这一来源下的检查项一并清掉 */
function onOfficialCancel(): void {
  sourceKind.value = "paste";
  clearScheme();
}

/** 用户改了方案名称：之后换一批检查项也不覆盖它 */
function onNameInput(): void {
  nameTouched.value = true;
}

/** 发起成功：到报告页看进度（任务还没结束时报告页显示进度） */
function onStarted(task: BlindCheckTask) {
  router.push({ name: "blind-check-report", params: { taskId: task.id } });
}
</script>

<template>
  <div class="blind-check-scheme">
    <header class="page-head">
      <div>
        <h1 class="page-title">暗标检查</h1>
        <p class="page-sub">
          确认检查方案 → 上传待检文档 → 开始检查。确认方案与上传文档不扣积分；检查项都不需要 AI
          研判时，本次检查免费；含需要 AI 研判的检查项时按用量计费。
        </p>
      </div>
    </header>

    <section class="scheme-step">
      <h2 class="step-title">第一步 · 检查方案</h2>

      <!-- 三种来源汇到下面同一个检查项编辑器 -->
      <div class="source-tabs" role="tablist" aria-label="检查方案的来源">
        <button
          v-for="tab in SOURCE_TABS"
          :key="tab.key"
          type="button"
          role="tab"
          class="source-tab"
          :class="{ 'is-active': sourceKind === tab.key }"
          :aria-selected="sourceKind === tab.key"
          @click="switchSource(tab.key)"
        >
          {{ tab.label }}
        </button>
      </div>

      <div class="source-panel">
        <RequirementPasteBox
          v-if="sourceKind === 'paste'"
          v-model="pasteText"
          @parsed="onPasteParsed"
        />
        <RequirementDocUpload
          v-else-if="sourceKind === 'upload'"
          v-model="uploadText"
          @parsed="onUploadParsed"
        />
        <!-- 官方方案（任务 09 的 OfficialSchemePicker）：用户点「使用这个方案」后检查项进下面的编辑器 -->
        <OfficialSchemePicker v-else @selected="onOfficialSelected" @cancel="onOfficialCancel" />
      </div>

      <CheckItemEditor
        v-model="items"
        v-model:valid="editorValid"
        :source-kind="sourceKind"
        :unparsed="unparsed"
        :notes="notes"
      />

      <div class="scheme-name-row">
        <label class="scheme-name-label" for="blind-check-scheme-name">方案名称</label>
        <a-input
          id="blind-check-scheme-name"
          v-model:value="schemeName"
          class="scheme-name-input"
          :maxlength="200"
          placeholder="给这套方案起个名字（不填则用待检文档的文件名）"
          @update:value="onNameInput"
        />
      </div>
    </section>

    <section class="upload-step">
      <h2 class="step-title">第二步 · 待检文档与发起</h2>
      <DocumentUploadStart
        :items="items"
        :scheme-name="schemeName"
        :source-kind="sourceKind"
        :official-scheme-id="officialSchemeId"
        :requirement-text="requirementText"
        :disabled="editorBusy"
        @started="onStarted"
      />
      <p class="step-note">发起后进入报告页：检查进行中显示进度，结束后显示报告。</p>
    </section>
  </div>
</template>

<style scoped>
.blind-check-scheme {
  display: flex;
  flex-direction: column;
  gap: 20px;
  padding: 20px 24px;
  border-radius: 12px;
  background: #fff;
}

.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.page-title {
  margin: 0;
  font-size: 18px;
  font-weight: 700;
  color: #222;
}

.page-sub {
  margin: 6px 0 0;
  font-size: 13px;
  color: #888;
}

.step-title {
  margin: 0 0 12px;
  font-size: 15px;
  font-weight: 600;
  color: #222;
}

.scheme-step {
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: 16px;
  border: 1px solid #e0e0e0;
  border-radius: 12px;
  background: #fff;
  min-width: 0;
}

.source-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.source-tab {
  padding: 5px 14px;
  border: 1px solid #d9d9d9;
  border-radius: 999px;
  background: #fff;
  color: #555;
  font: inherit;
  font-size: 13px;
  cursor: pointer;
  white-space: nowrap;
}

.source-tab:hover {
  color: #d7041a;
  border-color: #d7041a;
}

.source-tab.is-active {
  color: #fff;
  background: #d7041a;
  border-color: #d7041a;
}

.source-panel {
  min-width: 0;
}

.scheme-name-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 12px;
  min-width: 0;
}

.scheme-name-label {
  flex-shrink: 0;
  font-size: 13px;
  color: #555;
}

.scheme-name-input {
  flex: 1 1 16rem;
  min-width: 0;
}

.upload-step {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 16px;
  border: 1px solid #e0e0e0;
  border-radius: 12px;
  background: #fff;
  min-width: 0;
}

.step-note {
  margin: 0;
  font-size: 13px;
  color: #888;
}

@media (max-width: 767px) {
  .blind-check-scheme {
    padding: 14px 12px;
  }

  .scheme-step,
  .upload-step {
    padding: 12px;
  }
}
</style>
