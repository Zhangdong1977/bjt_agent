<script setup lang="ts">
/**
 * 暗标检查（方案化流程）· 官方方案选择器（任务 09）：按省份选一条官方方案，看过检查项与未导入清单后，
 * 点「使用这个方案」把检查项交给父组件（接检查项编辑器，与粘贴 / 上传要求走同一条路）。
 *
 * - 省份下拉只列有可选方案的省（GET /api/blind-check/scheme/official/provinces）；列表可按关键字检索标题 / 文号 /
 *   发布机关 / 适用范围 / 适用地区 / 省份，每条带可导入数 / 未导入数；征求意见稿、地市文件、单项目公告、部分提取、
 *   OCR 来源带标注（市县方案的标签写「市级文件 · 广东省潮州市」这类层级与地区，单项目公告标「仅供参考」）；
 * - 搜索栏边输边搜（停顿 300 毫秒再搜，回车或点放大镜立即搜）。检索是模糊的（任务 40，口径在服务端
 *   blind_check_scheme_search）：多个词用空格分开、顺序随意，容忍同音错字与跳过的字，按相关性排序；
 *   接口给出每个字段里命中的区间，这里用 <mark> 标出来；近似命中 / 只对上一部分词时结果那一行写明；
 * - 详情只读：元数据（文号、发布机关、施行日期、适用范围……）、检查项可读列表（能否自动检查、出处）、未导入清单
 *   （折叠，带原因）、原文里写明后果的句子、待复核事项、原文引文；
 * - 官方方案的检查项不分等级：一律按废标项计（check.level = fatal、check.level_source = scheme），所以这里不标等级；
 * - 官方方案不等于某个项目的要求：顶部固定「以项目招标文件为准」的提示；
 * - 「使用这个方案」emit selected({ items, schemeName, schemeId })：items 是提交形态 CheckItemInput[]。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { apiErrorText } from "@/utils/apiError";
import {
  getOfficialScheme,
  getOfficialSchemeProvinces,
  getOfficialSchemes,
  officialItemsToInput,
  splitBySpans,
} from "@/api/blindCheckOfficialScheme";
import type {
  OfficialItem,
  OfficialMatchMode,
  OfficialProvince,
  OfficialSchemeDetail,
  OfficialSchemeListItem,
  OfficialSchemeSummary,
} from "@/api/blindCheckOfficialScheme";
import { SUPPORT_MODE_LABELS } from "@/api/blindCheckScheme";
import type { CheckItemInput } from "@/api/blindCheckScheme";
import HighlightText from "@/components/blind-check/HighlightText.vue";

const props = withDefaults(
  defineProps<{
    /** 父组件要求整体不可操作（例如正在发起检查） */
    disabled?: boolean;
  }>(),
  { disabled: false },
);

const emit = defineEmits<{
  /** 用户点了「使用这个方案」：检查项（提交形态）、发起检查时用的方案名、官方方案 id */
  selected: [payload: { items: CheckItemInput[]; schemeName: string; schemeId: string }];
  /** 用户点了「不使用官方方案」 */
  cancel: [];
}>();

const ALL = "__all__";
// 输入停顿多久再搜（回车或点放大镜不等）
const SEARCH_DELAY_MS = 300;

const provinces = ref<OfficialProvince[]>([]);
const province = ref<string>(ALL);
const keyword = ref("");
const schemes = ref<OfficialSchemeListItem[]>([]);
const total = ref(0);
// 最近一次列表结果：是不是按关键字筛过、是怎么对上的（exact / fuzzy / partial）
const filtered = ref(false);
const matchMode = ref<OfficialMatchMode>("exact");
const loadingList = ref(false);
const listError = ref("");
// 当前在看详情的方案；null = 在列表页
const current = ref<OfficialSchemeDetail | null>(null);
const loadingDetail = ref(false);
const detailError = ref("");
const skippedOpen = ref<string[]>([]);
const basisOpen = ref<string[]>([]);
const quoteOpen = ref<string[]>([]);
let listSequence = 0;
let detailSequence = 0;
let searchTimer: ReturnType<typeof setTimeout> | undefined;

const provinceOptions = computed(() => [
  { value: ALL, label: "全部省份" },
  ...provinces.value.map((entry) => ({ value: entry.province, label: `${entry.province}（${entry.scheme_count} 条方案）` })),
]);

/** 列表卡片：方案 + 各字段按命中区间切开的文字（highlight 只标关键字对上的字） */
const cards = computed(() =>
  schemes.value.map((scheme) => ({
    scheme,
    tag: cardTag(scheme),
    title: splitBySpans(scheme.title, scheme.highlights.title),
    docNo: splitBySpans(dateText(scheme.doc_no), scheme.highlights.doc_no),
    issuer: splitBySpans(dateText(scheme.issuer), scheme.highlights.issuer),
    scope: splitBySpans(dateText(scheme.scope), scheme.highlights.scope),
    region: splitBySpans(scheme.region, scheme.highlights.region),
  })),
);

/** 结果那一行：近似命中 / 只对上一部分词时写明，免得被当成完全匹配 */
const resultLine = computed(() => {
  if (!filtered.value) return `共 ${total.value} 条可选方案`;
  if (matchMode.value === "fuzzy") return `没有完全包含关键字的方案；以下是相近的 ${total.value} 条，对上的字已标出`;
  if (matchMode.value === "partial") return `没有同时包含全部关键字的方案；以下是包含了其中一部分的 ${total.value} 条`;
  return `共 ${total.value} 条可选方案`;
});

/** 检查项按分组归齐，保持接口给的顺序 */
const itemGroups = computed(() => {
  const groups = new Map<string, OfficialItem[]>();
  for (const item of current.value?.items ?? []) {
    const label = item.check.group_label || "其他";
    groups.set(label, [...(groups.get(label) ?? []), item]);
  }
  return [...groups].map(([label, items]) => ({ label, items }));
});

/** 未导入清单按原因的小计 */
const skippedByReason = computed(() => {
  const counts = new Map<string, number>();
  for (const row of current.value?.skipped ?? []) counts.set(row.reason_label, (counts.get(row.reason_label) ?? 0) + 1);
  return [...counts].map(([label, count]) => `${label} ${count} 行`);
});

const dateText = (value: string | null | undefined): string => value || "—";

/** 方案层级标签：单项目公告 → 市县文件（带地区）→ 首轮里来源类别是市级写法的「地市文件」；省级方案没有标签 */
function levelTag(scheme: Pick<OfficialSchemeSummary, "is_project" | "region" | "admin_level" | "is_city">): { color: string; text: string } | null {
  if (scheme.is_project) return { color: "orange", text: "单项目公告 · 仅供参考" };
  if (scheme.region) return { color: "purple", text: `${scheme.admin_level || "地市"}文件 · ${scheme.region}` };
  if (scheme.is_city) return { color: "purple", text: "地市文件" };
  return null;
}

/** 列表卡片上的层级标签：地区那几个字单独交给 HighlightText 标高亮 */
function cardTag(scheme: OfficialSchemeSummary): { color: string; text: string; showRegion: boolean } | null {
  if (scheme.is_project) return { color: "orange", text: "单项目公告 · 仅供参考", showRegion: false };
  if (scheme.region) return { color: "purple", text: `${scheme.admin_level || "地市"}文件 · `, showRegion: true };
  if (scheme.is_city) return { color: "purple", text: "地市文件", showRegion: false };
  return null;
}

async function loadProvinces(): Promise<void> {
  try {
    provinces.value = (await getOfficialSchemeProvinces()).provinces;
  } catch (err) {
    listError.value = apiErrorText(err) || "官方方案的省份加载失败，请稍后重试";
  }
}

async function loadList(): Promise<void> {
  const sequence = ++listSequence;
  loadingList.value = true;
  listError.value = "";
  try {
    const result = await getOfficialSchemes({ province: province.value === ALL ? null : province.value, keyword: keyword.value.trim() || null });
    if (sequence !== listSequence) return; // 后发的请求先回来了：只认最后那一次
    schemes.value = result.items;
    total.value = result.total;
    filtered.value = !!result.keyword;
    matchMode.value = result.match_mode;
  } catch (err) {
    if (sequence === listSequence) listError.value = apiErrorText(err) || "官方方案列表加载失败，请稍后重试";
  } finally {
    if (sequence === listSequence) loadingList.value = false;
  }
}

/** 边输边搜：停一下再搜，免得每个字都打一次接口 */
function scheduleSearch(): void {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => void loadList(), SEARCH_DELAY_MS);
}

function searchNow(): void {
  clearTimeout(searchTimer);
  void loadList();
}

async function open(scheme: OfficialSchemeSummary): Promise<void> {
  const sequence = ++detailSequence;
  current.value = null;
  loadingDetail.value = true;
  detailError.value = "";
  skippedOpen.value = [];
  basisOpen.value = [];
  quoteOpen.value = [];
  try {
    const detail = await getOfficialScheme(scheme.id);
    if (sequence === detailSequence) current.value = detail;
  } catch (err) {
    if (sequence === detailSequence) detailError.value = apiErrorText(err) || "方案详情加载失败，请稍后重试";
  } finally {
    if (sequence === detailSequence) loadingDetail.value = false;
  }
}

function backToList(): void {
  detailSequence += 1; // 作废还在路上的详情请求
  current.value = null;
  detailError.value = "";
  loadingDetail.value = false;
}

function use(): void {
  const detail = current.value;
  if (!detail || !detail.items.length || props.disabled || loadingDetail.value) return;
  emit("selected", { items: officialItemsToInput(detail.items), schemeName: detail.name, schemeId: detail.id });
}

function cancel(): void {
  if (props.disabled) return;
  emit("cancel");
}

watch(keyword, scheduleSearch);
watch(province, () => {
  clearTimeout(searchTimer); // 换了省份就立刻按新省份搜，不等输入停顿
  void loadList();
});
onBeforeUnmount(() => clearTimeout(searchTimer));
onMounted(() => {
  void loadProvinces();
  void loadList();
});
</script>

<template>
  <div class="official-scheme-picker">
    <a-alert
      type="warning"
      show-icon
      message="以项目招标文件为准"
      description="官方方案是按各省官方发布的暗标评审文件整理的现成检查项。不少官方文件把具体格式、页数、无效投标认定委托给项目招标文件或交易中心的配套文件，这里的方案不等于某个项目的要求——使用前请对照项目招标文件逐项核对，不一致的以招标文件为准。"
    />

    <a-spin :spinning="loadingList">
      <section v-if="!current && !loadingDetail" class="list-pane">
        <div class="filter-row">
          <a-select
            v-model:value="province"
            class="province-select"
            :options="provinceOptions"
            :disabled="disabled"
            aria-label="省份"
          />
          <a-input-search
            v-model:value="keyword"
            class="keyword-input"
            allow-clear
            placeholder="搜省份、地区、标题、文号、发布机关；多个词用空格分开"
            :disabled="disabled"
            @search="searchNow"
          />
        </div>

        <a-alert v-if="listError" type="error" show-icon :message="listError">
          <template #action>
            <a-button size="small" :disabled="disabled" @click="loadList">重试</a-button>
          </template>
        </a-alert>

        <p v-if="!listError" class="result-line" :class="{ approximate: filtered && matchMode !== 'exact' }">
          {{ resultLine }}<span v-if="!filtered && provinces.length">；{{ provinces.map((entry) => entry.province).join("、") }}有可选方案</span>
        </p>

        <ul v-if="cards.length" class="scheme-list">
          <li v-for="card in cards" :key="card.scheme.id" class="scheme-card">
            <button type="button" class="scheme-title" :disabled="disabled" @click="open(card.scheme)">
              <HighlightText :parts="card.title" />
            </button>
            <div class="tag-row">
              <a-tag v-if="card.scheme.draft" color="orange">征求意见稿</a-tag>
              <a-tag v-if="card.tag" :color="card.tag.color">
                {{ card.tag.text }}<HighlightText v-if="card.tag.showRegion" :parts="card.region" />
              </a-tag>
              <a-tag v-if="card.scheme.status !== '已提取'" color="gold">{{ card.scheme.status }}</a-tag>
              <a-tag v-if="card.scheme.ocr_sourced">OCR 来源</a-tag>
            </div>
            <div class="scheme-meta">
              <span><span class="field-label">文号</span><HighlightText :parts="card.docNo" /></span>
              <span><span class="field-label">发布机关</span><HighlightText :parts="card.issuer" /></span>
              <span><span class="field-label">施行日期</span>{{ dateText(card.scheme.effective_on) }}</span>
            </div>
            <p class="scheme-scope"><span class="field-label">适用范围</span><HighlightText :parts="card.scope" /></p>
            <div class="scheme-counts">
              <span>可导入 {{ card.scheme.item_count }} 项</span>
              <span :class="{ 'has-skipped': card.scheme.skipped_count }">未导入 {{ card.scheme.skipped_count }} 行</span>
              <span v-if="card.scheme.needs_review_count" class="review-count">采集时有 {{ card.scheme.needs_review_count }} 条待复核</span>
            </div>
          </li>
        </ul>
        <a-empty v-else-if="!listError && !loadingList" description="没有匹配的官方方案：换一个省份或关键字试试（多个词用空格分开）" />
      </section>
    </a-spin>

    <a-spin v-if="current || loadingDetail" :spinning="loadingDetail">
      <section class="detail-pane">
        <a-alert v-if="detailError" type="error" show-icon :message="detailError" />
        <a-button v-if="detailError" type="link" size="small" :disabled="disabled" @click="backToList">返回方案列表</a-button>

        <template v-if="current">
          <a-button type="link" size="small" class="back-button" :disabled="disabled" @click="backToList">← 返回方案列表</a-button>
          <h3 class="detail-title">{{ current.title }}</h3>
          <div class="tag-row">
            <a-tag v-if="current.draft" color="orange">征求意见稿</a-tag>
            <a-tag v-if="levelTag(current)" :color="levelTag(current)?.color">{{ levelTag(current)?.text }}</a-tag>
            <a-tag v-if="current.status !== '已提取'" color="gold">{{ current.status }}</a-tag>
            <a-tag v-if="current.ocr_sourced">OCR 来源</a-tag>
          </div>

          <dl class="meta-grid">
            <dt>文号</dt><dd>{{ dateText(current.doc_no) }}</dd>
            <dt>发布机关</dt><dd>{{ dateText(current.issuer) }}</dd>
            <dt>发布日期</dt><dd>{{ dateText(current.published_on) }}</dd>
            <dt>施行日期</dt><dd>{{ dateText(current.effective_on) }}</dd>
            <dt>有效期</dt><dd>{{ dateText(current.valid_until) }}</dd>
            <dt>来源类别</dt><dd>{{ dateText(current.source_kind) }}</dd>
            <dt>适用范围</dt><dd>{{ dateText(current.scope) }}</dd>
            <dt>适用地区</dt><dd>{{ dateText(current.region) }}</dd>
            <dt>采集情况</dt><dd>{{ current.status }}，{{ dateText(current.collected_at) }} 采集</dd>
            <dt>原文出处</dt>
            <dd>
              <a v-if="current.source_url" :href="current.source_url" target="_blank" rel="noopener noreferrer">查看官方原文</a>
              <template v-else>—</template>
            </dd>
          </dl>
          <p v-if="current.entry_note" class="plain-note">{{ current.entry_note }}</p>
          <p v-if="current.notes" class="plain-note">{{ current.notes }}</p>

          <div v-if="current.needs_review.length || current.missing_files.length" class="review-box">
            <p class="review-title">
              采集时有 {{ current.needs_review.length }} 条待人工复核<template v-if="current.missing_files.length">、{{ current.missing_files.length }} 份文件没取到</template>；下面的说明请一并核对
            </p>
            <ul class="review-list">
              <li v-for="(note, index) in current.needs_review" :key="`review-${index}`"><strong>{{ note.what }}</strong>：{{ note.detail }}</li>
              <li v-for="(missing, index) in current.missing_files" :key="`missing-${index}`">没取到：{{ missing.what }}（{{ missing.problem }}）</li>
            </ul>
          </div>

          <div class="use-row">
            <span class="use-summary">
              可导入 {{ current.item_count }} 项<template v-if="current.skipped.length">；另有 {{ current.skipped.length }} 行未导入</template>
            </span>
            <a-button type="primary" :disabled="disabled || !current.items.length" @click="use">使用这个方案</a-button>
            <a-button :disabled="disabled" @click="cancel">不使用官方方案</a-button>
          </div>

          <section class="detail-section">
            <h4 class="section-title">检查项（可导入 {{ current.item_count }} 项）</h4>
            <p class="section-hint">
              检查项不分等级，一律按废标项计：不符合其中任一项即属废标情形。使用后可以在检查项列表里逐项修改、停用或删除。
            </p>
            <div v-for="group in itemGroups" :key="group.label" class="item-group">
              <h5 class="group-title">{{ group.label }}</h5>
              <ul class="item-list">
                <li v-for="item in group.items" :key="item.row" class="item-row">
                  <div class="row-head">
                    <span class="item-title">{{ item.check.label }}</span>
                    <a-tag class="mode-tag">{{ SUPPORT_MODE_LABELS[item.support_mode] }}</a-tag>
                  </div>
                  <div class="row-body">
                    <div class="raw-line">
                      <span class="field-label">要求</span>
                      <span>{{ item.check.raw || "未设置" }}</span>
                      <span v-if="item.check.display && item.check.display !== item.check.raw" class="normalized">按「{{ item.check.display }}」检查</span>
                    </div>
                    <p v-if="item.check.note" class="plain-note">{{ item.check.note }}</p>
                    <div v-if="item.check.source.quote" class="source-line">
                      <span>
                        出处<template v-if="item.check.source.where">（{{ item.check.source.where }}）</template>：「{{ item.check.source.quote }}」
                      </span>
                    </div>
                    <ul v-if="item.check.warnings?.length" class="warning-list">
                      <li v-for="(warning, warningIndex) in item.check.warnings" :key="warningIndex">{{ warning }}</li>
                    </ul>
                  </div>
                </li>
              </ul>
            </div>
          </section>

          <a-collapse v-if="current.skipped.length" v-model:activeKey="skippedOpen" class="fold" :bordered="false">
            <a-collapse-panel key="skipped" :header="`未导入的检查项（${current.skipped.length} 行）`">
              <p class="section-hint">
                这些行没有进检查项，原因逐行列在下面。以项目招标文件为准：确实是本项目要求的，使用方案后可以在检查项列表里手动添加。
              </p>
              <p class="reason-summary">按原因：{{ skippedByReason.join("；") }}</p>
              <ul class="skipped-list">
                <li v-for="row in current.skipped" :key="row.row" class="skipped-row">
                  <div class="row-head">
                    <span class="row-no">第 {{ row.row }} 行</span>
                    <span class="item-title">{{ row.group }} · {{ row.label }}</span>
                    <a-tag color="orange">{{ row.reason_label }}</a-tag>
                  </div>
                  <div class="skipped-body">
                    <span class="field-label">要求</span>
                    <span>{{ row.value || "（留空）" }}</span>
                  </div>
                  <p class="skipped-detail">{{ row.detail }}</p>
                </li>
              </ul>
            </a-collapse-panel>
          </a-collapse>

          <a-collapse v-if="current.level_basis.length" v-model:activeKey="basisOpen" class="fold" :bordered="false">
            <a-collapse-panel key="basis" :header="`原文关于后果的规定（${current.level_basis.length} 句）`">
              <ul class="quote-list">
                <li v-for="(basis, index) in current.level_basis" :key="`basis-${index}`">
                  <span class="where">{{ basis.where }}</span>
                  <span>{{ basis.quote }}</span>
                </li>
              </ul>
            </a-collapse-panel>
          </a-collapse>

          <a-collapse v-if="current.quotes.length" v-model:activeKey="quoteOpen" class="fold" :bordered="false">
            <a-collapse-panel key="quotes" :header="`招标原文引文（${current.quotes.length} 条）`">
              <ul class="quote-list">
                <li v-for="(line, index) in current.quotes" :key="`quote-${index}`">
                  <span class="where">{{ line.where }}</span>
                  <span>{{ line.text }}</span>
                </li>
              </ul>
            </a-collapse-panel>
          </a-collapse>
        </template>
      </section>
    </a-spin>
  </div>
</template>

<style scoped>
.official-scheme-picker {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
}

.filter-row {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}

.province-select {
  min-width: 13rem;
}

.keyword-input {
  flex: 1;
  min-width: 12rem;
}

.result-line,
.section-hint,
.reason-summary,
.plain-note {
  margin: 0;
  font-size: 0.85rem;
  color: var(--muted);
}

.scheme-list {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.scheme-card {
  padding: 0.7rem 0.9rem;
  border: 1px solid var(--line);
  border-radius: var(--r);
  background: var(--bg2);
}

.scheme-title {
  display: block;
  padding: 0;
  border: 0;
  background: none;
  color: var(--text);
  font: inherit;
  font-weight: 500;
  text-align: left;
  cursor: pointer;
}

.scheme-title:hover:not(:disabled) {
  color: var(--red);
}

.result-line.approximate {
  color: var(--amber);
}

.scheme-title:disabled {
  cursor: not-allowed;
}

.tag-row {
  display: flex;
  flex-wrap: wrap;
  gap: 0.25rem;
  margin-top: 0.25rem;
}

.tag-row :deep(.ant-tag) {
  margin-inline-end: 0;
}

.scheme-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 0.25rem 1rem;
  margin-top: 0.35rem;
  font-size: 0.85rem;
  color: var(--sub);
}

.scheme-scope {
  margin: 0.25rem 0 0;
  font-size: 0.85rem;
  color: var(--sub);
}

.field-label {
  margin-right: 0.35rem;
  color: var(--muted);
}

.scheme-counts {
  display: flex;
  flex-wrap: wrap;
  gap: 0.25rem 1rem;
  margin-top: 0.4rem;
  font-size: 0.85rem;
}

.scheme-counts .has-skipped,
.review-count {
  color: var(--amber);
}

.detail-pane {
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
}

.back-button {
  align-self: flex-start;
  padding-left: 0;
}

.detail-title {
  margin: 0;
  font-size: 1.05rem;
  color: var(--text);
}

.meta-grid {
  display: grid;
  grid-template-columns: max-content 1fr;
  gap: 0.25rem 0.9rem;
  margin: 0;
  font-size: 0.85rem;
}

.meta-grid dt {
  color: var(--muted);
}

.meta-grid dd {
  margin: 0;
  color: var(--text);
  overflow-wrap: anywhere;
}

.review-box {
  padding: 0.6rem 0.85rem;
  border: 1px solid var(--amber);
  border-radius: var(--r);
}

.review-title {
  margin: 0 0 0.25rem;
  font-size: 0.85rem;
  color: var(--amber);
}

.review-list {
  margin: 0;
  padding-left: 1.1rem;
  font-size: 0.85rem;
  color: var(--sub);
}

.use-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.75rem;
  padding: 0.7rem 0.85rem;
  border: 1px solid var(--line);
  border-radius: var(--r);
  background: var(--bg2);
}

.use-summary {
  flex: 1;
  min-width: 12rem;
  font-size: 0.85rem;
  color: var(--sub);
}

.detail-section {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
}

.section-title {
  margin: 0;
  font-size: 0.95rem;
  font-weight: 500;
  color: var(--text);
}

.group-title {
  margin: 0.25rem 0 0;
  font-size: 0.85rem;
  font-weight: 500;
  color: var(--muted);
}

.item-list,
.skipped-list,
.quote-list {
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.item-row,
.skipped-row {
  padding: 0.55rem 0.8rem;
  border: 1px solid var(--line);
  border-radius: var(--r-sm);
}

.row-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.35rem;
}

.row-head :deep(.ant-tag) {
  margin-inline-end: 0;
}

.item-title {
  font-weight: 500;
  color: var(--text);
}

.row-no {
  font-size: 0.8rem;
  color: var(--muted);
}

.row-body {
  display: flex;
  flex-direction: column;
  gap: 0.25rem;
  margin-top: 0.3rem;
  font-size: 0.85rem;
  color: var(--sub);
}

.raw-line,
.skipped-body {
  display: flex;
  flex-wrap: wrap;
  gap: 0.25rem 0.6rem;
  align-items: baseline;
}

.normalized {
  color: var(--muted);
}

.source-line {
  display: flex;
  flex-direction: column;
  gap: 0.15rem;
  color: var(--muted);
  overflow-wrap: anywhere;
}

.warning-list {
  margin: 0;
  padding-left: 1.1rem;
  color: var(--amber);
}

.skipped-body {
  margin-top: 0.25rem;
}

.skipped-detail {
  margin: 0.2rem 0 0;
  font-size: 0.8rem;
  color: var(--muted);
  overflow-wrap: anywhere;
}

.reason-summary {
  margin: 0 0 0.4rem;
}

.quote-list li {
  display: flex;
  flex-wrap: wrap;
  gap: 0.25rem 0.6rem;
  align-items: baseline;
  font-size: 0.85rem;
  color: var(--sub);
}

.quote-list .where {
  color: var(--muted);
}

.fold :deep(.ant-collapse-header) {
  font-weight: 500;
}
</style>
