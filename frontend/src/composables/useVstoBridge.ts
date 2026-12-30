import { onMounted, onUnmounted, ref } from "vue";

/**
 * VSTO WebView2 JSON bridge for the /vsto/* task-pane pages.
 *
 * 复用暗标检查已验证的 `bjt.vsto.*` 协议族，并为标书生成/扩写润色提供
 * 写通道（selection 读取、Markdown 插入、选区替换）。消息均为「页面发、
 * 插件回 result」的 request/response 形态，凭 request_id 关联。
 */

export interface VstoDocumentContext {
  document_name: string;
  document_key: string;
  document_revision: string;
  snapshot_id: string;
}

export interface VstoBridgeResult {
  success: boolean;
  code?: string | null;
  error?: string | null;
  snapshot_id?: string | null;
  [key: string]: unknown;
}

/** 插件在 bjt.vsto.context 里报出的能力标记（如 style.describe）；旧插件没有这个字段。 */
export const VSTO_CAPABILITY = {
  styleDescribe: "style.describe",
  stylePresetApply: "style.preset.apply",
  styleWindowOpen: "style.window.open",
} as const;

/** 当前文档一种样式（正文或标题 N）的定义；插件读不到的项为 null。 */
export interface VstoStyleInfo {
  font_far_east: string | null;
  font_ascii: string | null;
  size_pt: number | null;
  bold: boolean | null;
  color: string | null;
  line_spacing_rule:
    | "single"
    | "one_point_five"
    | "double"
    | "at_least"
    | "exactly"
    | "multiple"
    | null;
  line_spacing_pt: number | null;
  first_line_indent_chars: number | null;
  first_line_indent_pt: number | null;
}

/** bjt.vsto.style.describe 成功时的 data。 */
export interface VstoStyleDescription {
  normal: VstoStyleInfo | null;
  /** 固定六项，level 为 1–6；某一级读不到时只有 level、其余字段为 null。 */
  headings: Array<VstoStyleInfo & { level: number }>;
  preset: { available: boolean; has_body: boolean } | null;
}

export interface VstoDescribeStylesResult extends VstoBridgeResult {
  data?: VstoStyleDescription | null;
}

/** bjt.vsto.style.preset.apply 成功时的 data。 */
export interface VstoStylePresetApplyData {
  heading_levels: number[];
  body_applied: boolean;
}

export interface VstoApplyStylePresetResult extends VstoBridgeResult {
  data?: VstoStylePresetApplyData | null;
}

export type VstoOpenStyleSettingsResult = VstoBridgeResult;

type VstoWindow = Window & {
  chrome?: {
    webview?: {
      postMessage: (value: unknown) => void;
      addEventListener: (type: string, listener: (event: MessageEvent) => void) => void;
      removeEventListener: (type: string, listener: (event: MessageEvent) => void) => void;
    };
  };
};

const RESULT_TYPES = new Set([
  "bjt.vsto.selection.result",
  "bjt.vsto.insert.result",
  "bjt.vsto.selection.replace.result",
  "bjt.vsto.section.replace.result",
  "bjt.vsto.bookmark.create.result",
  "bjt.vsto.material.list.result",
  "bjt.vsto.material.upload.result",
  "bjt.vsto.sections.remove.result",
  "bjt.vsto.style.describe.result",
  "bjt.vsto.style.preset.apply.result",
  "bjt.vsto.style.window.open.result",
  // 暗标检查方案化：报告的问题树点一条 → Word 跳过去（旧流程的同名结果没有 request_id，进不了这张表）
  "bjt.vsto.locate.result",
]);

/** 暗标检查方案化：一处问题在文档里的位置（来自批注文档的锚点表，缺锚点时用违规记录自己的字段）。 */
export interface SchemeLocateTarget {
  /** text=选中违规文字 / paragraph=选中整段 / section=所在节开头 / header、footer=页眉页脚里的文字 / document=文首 */
  kind: "text" | "paragraph" | "section" | "header" | "footer" | "document";
  story: string;
  paragraph_index: number | null;
  section_index: number | null;
  /** 在目标范围里找的文字（Word Find 的写法，`^` 要写成 `^^`）；空 = 不找文字，直接按段 / 节跳 */
  query: string;
}

function newRequestId(prefix: string) {
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `${prefix}-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

export function useVstoBridge() {
  const available = ref(false);
  const contextReady = ref(false);
  const documentContext = ref<VstoDocumentContext | null>(null);
  /** 插件报的能力标记；bjt.vsto.context 没带 capabilities（旧插件）时为空数组。 */
  const capabilities = ref<string[]>([]);
  const pending = new Map<
    string,
    {
      resolve: (value: VstoBridgeResult) => void;
      reject: (reason: Error) => void;
      timer: number;
      timeoutMs: number;
      onProgress?: (done: number, total: number) => void;
    }
  >();
  let listener: ((event: MessageEvent) => void) | null = null;

  function webview() {
    return (window as VstoWindow).chrome?.webview || null;
  }

  function post(message: Record<string, unknown>) {
    webview()?.postMessage(message);
  }

  function handleMessage(event: MessageEvent) {
    let value: unknown = event.data;
    if (typeof value === "string") {
      try {
        value = JSON.parse(value);
      } catch {
        return;
      }
    }
    if (!value || typeof value !== "object") return;
    const payload = value as Record<string, unknown>;
    const type = String(payload.type || "");

    if (type === "bjt.vsto.context") {
      if (payload.success === false || payload.error) {
        contextReady.value = false;
        return;
      }
      const data = (payload.data || {}) as Record<string, unknown>;
      const next: VstoDocumentContext = {
        document_name: String(data.document_name || ""),
        document_key: String(data.document_key || ""),
        document_revision: String(data.document_revision || ""),
        snapshot_id: String(data.snapshot_id || ""),
      };
      if (next.document_key && next.document_revision && next.snapshot_id) {
        documentContext.value = next;
        contextReady.value = true;
        capabilities.value = Array.isArray(data.capabilities)
          ? data.capabilities.filter((item): item is string => typeof item === "string")
          : [];
      }
      return;
    }

    if (type === "bjt.vsto.insert.progress" || type === "bjt.vsto.material.upload.progress") {
      const requestId = String(payload.request_id || "");
      const entry = pending.get(requestId);
      if (entry) {
        // 插件仍在逐块写入（全量标书实测 30 分钟量级）：续期超时计时器，
        // 只在"距上次进度 timeoutMs 仍无消息"时才判定插件无响应。
        window.clearTimeout(entry.timer);
        entry.timer = window.setTimeout(() => {
          pending.delete(requestId);
          entry.reject(new Error("Word 插件未响应，请确认插件版本已更新后重试"));
        }, entry.timeoutMs);
        entry.onProgress?.(Number(payload.done) || 0, Number(payload.total) || 0);
      }
      return;
    }

    if (RESULT_TYPES.has(type)) {
      const requestId = String(payload.request_id || "");
      const entry = pending.get(requestId);
      if (!entry) return;
      pending.delete(requestId);
      window.clearTimeout(entry.timer);
      const result: VstoBridgeResult = {
        success: payload.success === true,
        code: payload.code ? String(payload.code) : null,
        error: payload.error ? String(payload.error) : null,
        snapshot_id: payload.snapshot_id ? String(payload.snapshot_id) : null,
      };
      for (const [key, valueOfKey] of Object.entries(payload)) {
        if (!(key in result)) result[key] = valueOfKey;
      }
      entry.resolve(result);
    }
  }

  function request(
    message: Record<string, unknown>,
    timeoutMs = 20_000,
    onProgress?: (done: number, total: number) => void,
  ): Promise<VstoBridgeResult> {
    return new Promise((resolve, reject) => {
      if (!webview()) {
        reject(new Error("Word 插件桥不可用，请从 Word 任务面板打开本页"));
        return;
      }
      const requestId = String(message.request_id || "") || newRequestId("bridge");
      const timer = window.setTimeout(() => {
        pending.delete(requestId);
        reject(new Error("Word 插件未响应，请确认插件版本已更新后重试"));
      }, timeoutMs);
      pending.set(requestId, { resolve, reject, timer, timeoutMs, onProgress });
      post({ ...message, request_id: requestId });
    });
  }

  /** 读取当前 Word 选中文本（插件侧截断至 20000 字）。 */
  function requestSelection() {
    return request({ type: "bjt.vsto.selection.request" }, 15_000);
  }

  /** 在锚点/光标处插入 Markdown；返回 code="snapshot_stale" 时可重试。
   * 全量标书写入按标题逐段进 Word，实测可达 30 分钟（含逐张插图表），timeoutMs
   * 必须按内容规模给足；新插件每写完一块会回 progress 消息续期超时并触发
   * onProgress，静态超时只在插件彻底停摆（无任何进度）时兜底。
   * images：图表附件（"bjt-chart://N" → PNG dataURL），Markdown 中以
   * `![题注](bjt-chart://N)` 独立图片行引用；仅新版插件识别，旧插件按普通文本降级。 */
  function insertMarkdown(
    content: string,
    options: {
      label?: string;
      snapshotId?: string | null;
      anchor?: "cursor" | "end";
      timeoutMs?: number;
      images?: Record<string, string>;
      onProgress?: (done: number, total: number) => void;
    } = {},
  ) {
    return request(
      {
        type: "bjt.vsto.insert",
        content,
        label: options.label || "AI 写入",
        snapshot_id: options.snapshotId ?? null,
        anchor: options.anchor || "cursor",
        ...(options.images && Object.keys(options.images).length ? { images: options.images } : {}),
      },
      options.timeoutMs ?? 60_000,
      options.onProgress,
    );
  }

  /** 校验当前选区与 originalText 一致后替换为 Markdown（一个撤销单元）。 */
  function replaceSelection(originalText: string, content: string, label?: string) {
    return request(
      {
        type: "bjt.vsto.selection.replace",
        original_text: originalText,
        content,
        label: label || "AI 替换",
      },
      60_000,
    );
  }

  /** AI编标：在书签锚点后插入本章 Markdown，插件写完把锚点书签推进到本章末尾，
   * 并按 sectionBookmarks 打章首/章尾书签对（ADR-0001 逐章写入）。
   * 旧插件不认识 anchor_bookmark，按未知字段忽略后走光标插入——发版同步后不存在。 */
  function insertSection(
    content: string,
    options: {
      anchorBookmark: string;
      sectionStartBookmark: string;
      sectionEndBookmark: string;
      label?: string;
      images?: Record<string, string>;
      timeoutMs?: number;
      onProgress?: (done: number, total: number) => void;
    },
  ) {
    return request(
      {
        type: "bjt.vsto.insert",
        content,
        label: options.label || "AI 撰写",
        snapshot_id: null,
        anchor: "bookmark",
        anchor_bookmark: options.anchorBookmark,
        section_bookmarks: {
          start: options.sectionStartBookmark,
          end: options.sectionEndBookmark,
        },
        ...(options.images && Object.keys(options.images).length
          ? { images: options.images }
          : {}),
      },
      options.timeoutMs ?? 10 * 60_000,
      options.onProgress,
    );
  }

  /** AI编标：在当前 Word 光标处创建/重建插入锚点书签（§5.6 初始锚点；
   * 书签被删后的「重新定位插入点」软降级复用同一消息）。 */
  function createBookmark(name: string, options: { timeoutMs?: number } = {}) {
    return request(
      { type: "bjt.vsto.bookmark.create", name },
      options.timeoutMs ?? 15_000,
    );
  }

  /** AI编标：单章重生成的落 Word 路径——按书签对删旧章插新章，同一撤销单元；
   * 书签被用户删除时回 code="bookmark_missing"，页面引导重新定位。
   * anchorBookmark：锚点书签落在被删范围内时由插件推进到新章末尾（可选）。 */
  function sectionReplace(
    startBookmark: string,
    endBookmark: string,
    content: string,
    options: {
      sectionStartBookmark?: string;
      sectionEndBookmark?: string;
      anchorBookmark?: string;
      label?: string;
      images?: Record<string, string>;
      timeoutMs?: number;
    } = {},
  ) {
    return request(
      {
        type: "bjt.vsto.section.replace",
        start_bookmark: startBookmark,
        end_bookmark: endBookmark,
        content,
        label: options.label || "AI 重写本章",
        ...(options.anchorBookmark ? { anchor_bookmark: options.anchorBookmark } : {}),
        ...(options.sectionStartBookmark && options.sectionEndBookmark
          ? {
              section_bookmarks: {
                start: options.sectionStartBookmark,
                end: options.sectionEndBookmark,
              },
            }
          : {}),
        ...(options.images && Object.keys(options.images).length
          ? { images: options.images }
          : {}),
      },
      options.timeoutMs ?? 10 * 60_000,
    );
  }

  /** AI编标 M2：查客户端素材库元数据（分类筛选；插件经 localhost bridgeList 只回元数据）。
   * 返回 data.items；客户端未启动时插件回 success=false + error。 */
  function listClientMaterials(classifyId?: string, options: { timeoutMs?: number } = {}) {
    return request(
      { type: "bjt.vsto.material.list", classify_id: classifyId || null },
      options.timeoutMs ?? 15_000,
    );
  }

  /** AI编标 M2：把勾选的客户端素材逐份读流上传云端素材池（插件带短时 JWT 转发，
   * 逐份回 progress，单份失败不阻断整批；结果在 result.results 里逐份列出）。 */
  function uploadClientMaterials(
    items: Array<{ id: string; url: string; filename: string }>,
    uploadUrl: string,
    authToken: string,
    category?: string,
    options: { timeoutMs?: number; onProgress?: (done: number, total: number) => void } = {},
  ) {
    return request(
      {
        type: "bjt.vsto.material.upload",
        items,
        upload_url: uploadUrl,
        auth_token: authToken,
        category: category || null,
      },
      options.timeoutMs ?? 180_000,
      options.onProgress,
    );
  }

  /** AI编标 M2：移除全部 AI 内容（决策 31）——插件按书签前缀整删全部章节、清残留书签，
   * 单一撤销单元（一次 Ctrl+Z 整体恢复）；书签缺失章节跳过并在结果里计 removed/missing。 */
  function sectionsRemove(sectionPrefix: string, label?: string) {
    return request(
      {
        type: "bjt.vsto.sections.remove",
        section_prefix: sectionPrefix,
        label: label || "移除 AI 撰写内容",
      },
      60_000,
    );
  }

  /** 插件是否报出了某个能力标记（见 VSTO_CAPABILITY）。 */
  function hasCapability(name: string) {
    return capabilities.value.includes(name);
  }

  /** 读当前文档正文与标题 1–6 的样式定义及常用设置可不可用（只读；失败时 success=false）。 */
  function describeStyles(options: { timeoutMs?: number } = {}) {
    return request({ type: "bjt.vsto.style.describe" }, options.timeoutMs ?? 15_000) as Promise<VstoDescribeStylesResult>;
  }

  /** 把插件保存的常用设置套到当前文档的样式定义上（不刷全文已有段落、不保存文档）。 */
  function applyStylePreset(options: { timeoutMs?: number } = {}) {
    return request({ type: "bjt.vsto.style.preset.apply" }, options.timeoutMs ?? 30_000) as Promise<VstoApplyStylePresetResult>;
  }

  /** 打开插件的「标题及正文格式设置」窗口；窗口显示出来即回复，不等它关闭。 */
  function openStyleSettings(options: { timeoutMs?: number } = {}) {
    return request({ type: "bjt.vsto.style.window.open" }, options.timeoutMs ?? 10_000) as Promise<VstoOpenStyleSettingsResult>;
  }

  /** 暗标检查方案化（2026-12-24）：让 Word 跳到一处问题并选中它——段落格式类选中整段，页面设置类跳到所在节开头；
   *  只选中、不在文档上加任何标注。documentKey 是被检查文档的身份（路径哈希）：Word 里换了一份文档时插件会拒绝。
   *  成功回 success=true；失败回 success=false + error（一句给人看的原因）。 */
  function locateScheme(target: SchemeLocateTarget, documentKey: string | null) {
    return request({ type: "bjt.vsto.locate", flow: "scheme", document_key: documentKey, ...target }, 15_000);
  }

  onMounted(() => {
    const bridge = webview();
    if (!bridge) return;
    available.value = true;
    listener = handleMessage;
    bridge.addEventListener("message", handleMessage);
    post({ type: "bjt.vsto.ready" });
  });

  onUnmounted(() => {
    for (const [, entry] of pending) {
      window.clearTimeout(entry.timer);
      entry.reject(new Error("页面已关闭，操作取消"));
    }
    pending.clear();
    const bridge = webview();
    if (bridge && listener) bridge.removeEventListener("message", listener);
  });

  return {
    available,
    contextReady,
    documentContext,
    capabilities,
    hasCapability,
    describeStyles,
    applyStylePreset,
    openStyleSettings,
    requestSelection,
    insertMarkdown,
    replaceSelection,
    insertSection,
    sectionReplace,
    createBookmark,
    listClientMaterials,
    uploadClientMaterials,
    sectionsRemove,
    locateScheme,
    postBridge: post,
  };
}
