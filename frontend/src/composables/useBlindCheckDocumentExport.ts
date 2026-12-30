import { onBeforeMount, onUnmounted, ref } from "vue";
import { blindCheckDocumentUploadUrl, blindCheckToken, type BlindCheckDocument } from "@/api/blindCheck";
import { MAX_UPLOAD_SIZE_BYTES } from "@/utils/uploadValidation";

/**
 * 插件端方案化暗标检查的第一步：让 Word 插件把当前文档（含未保存修改）导出成 .docx 副本并上传
 * （任务 22）。封装「确认插件能力 → 把上传地址与令牌交给插件 → 监听进度 → 拿到服务端返回的
 * 文档对象」这条链；拿到 document.id 后由调用方发起检查（startSchemeBlindCheckTask）。
 *
 * 协议（插件侧 platform/DocumentUploadBridge.cs、MyTaskPane.DocumentUpload.cs）：
 *   页面 → 插件  bjt.vsto.document.upload          { request_id, upload_url, auth_token, document_key?, max_bytes? }
 *   页面 → 插件  bjt.vsto.document.upload.cancel   { request_id } 或 { all: true }
 *   插件 → 页面  bjt.vsto.document.upload.progress { request_id, phase: "export" | "upload", sent, total }
 *   插件 → 页面  bjt.vsto.document.upload.result   { request_id, success, code, error, data }
 *   能力声明     bjt.vsto.context.data.supports_document_upload === true（旧插件没有这个字段）
 *
 * 不接路由、不改页面：页面组装在任务 23。
 */

export type BlindDocumentExportMethod = "save_copy_as" | "file_copy" | "clipboard_snapshot";
export type BlindDocumentUploadPhase = "export" | "upload";

export interface BlindDocumentUploadProgress {
  phase: BlindDocumentUploadPhase;
  /** 已上传字节数；export 阶段恒为 0 */
  sent: number;
  /** 副本总字节数；export 阶段恒为 0 */
  total: number;
}

/** 失败分流。unsupported = 插件不支持或不在插件窗格里；cancelled = 用户取消（含点掉宿主弹出的对话框）；
 *  export_failed = 导出副本这一步失败（非 docx、加密、换了文档、超上限…）；
 *  upload_failed = 上传这一步失败（网络、登录态、服务端拒绝）；
 *  timeout = 插件长时间没有任何消息（进度活性判定：上传段连续 120 秒、导出段连续 15 分钟，见文件顶部两个常量）。 */
export type BlindDocumentUploadErrorKind = "unsupported" | "cancelled" | "export_failed" | "upload_failed" | "timeout";

export class BlindDocumentUploadError extends Error {
  readonly kind: BlindDocumentUploadErrorKind;
  /** 机器码：插件回的 code；页面自己拦下的错误用页面自己的码（no_token / upload_url_not_allowed / invalid_response），
   *  纯等待类的错误（桥不可用、静默超时、不在插件窗格里）为 null */
  readonly code: string | null;

  constructor(kind: BlindDocumentUploadErrorKind, message: string, code: string | null = null) {
    super(message);
    this.name = "BlindDocumentUploadError";
    this.kind = kind;
    this.code = code;
  }
}

export interface BlindDocumentUploadSuccess {
  /** POST /documents/blind-check 的返回，id 用于发起检查 */
  document: BlindCheckDocument;
  /** 实际上报的文件名（插件按文档名整理过，恒为 .docx） */
  fileName: string;
  fileSize: number;
  exportMethod: BlindDocumentExportMethod;
  /** false = 副本经「兼容快照」导出，样式与文档属性可能与原件有差异，页面应提示结果仅供参考 */
  fidelityExact: boolean;
  /** 插件回的完整 data（含 read_only / protection_type / document_key） */
  raw: Record<string, unknown>;
}

export interface BlindDocumentUploadOptions {
  /** 文档上下文里的 document_key；传了插件会核对仍是同一份文档（内容改没改不算切换） */
  documentKey?: string | null;
  /** 服务端单文件上限（字节），缺省与网页上传同一常量 */
  maxBytes?: number;
  onProgress?: (progress: BlindDocumentUploadProgress) => void;
  /** 页面侧取消（离开页面、用户点取消）：会通知插件停止并删掉临时副本 */
  signal?: AbortSignal;
}

const REQUEST_TYPE = "bjt.vsto.document.upload";
const CANCEL_TYPE = "bjt.vsto.document.upload.cancel";
const PROGRESS_TYPE = "bjt.vsto.document.upload.progress";
const RESULT_TYPE = "bjt.vsto.document.upload.result";
const CONTEXT_TYPE = "bjt.vsto.context";
const READY_TYPE = "bjt.vsto.ready";
const CAPABILITY_FIELD = "supports_document_upload";

/**
 * 进度活性的静默阈值（2026-12-17 定）：上传请求发出后，插件每读到一批字节就回调一次进度（C# 侧
 * ProgressStream → DocumentUploadProgress.Report，至多每 250 毫秒一条），网络停滞、正文发完等服务端应答
 * 这几段另有每 30 秒一条原值心跳（ProgressHeartbeat）。所以「连续 120 秒没有任何 progress」只可能是
 * 插件或网络已经停摆。页面不再设固定的绝对时限：超大文件在慢网上要传多久就传多久，一直显示进度。
 * 与 08 号文档里大文档暗标「进度心跳活性判定、不比墙钟」是同一原则。
 */
const PROGRESS_SILENCE_TIMEOUT_MS = 120_000;

/**
 * 导出段的静默阈值单独放宽。导出（SaveCopyAs）是 Word 主线程上一次阻塞的 COM 调用，任务窗格与
 * WebView2 就在这条线程上，期间插件的任何消息（包括心跳）都排在后面、要等 SaveCopyAs 返回才送达；
 * 大文档导出可能跑几分钟。所以从收到首条 export 进度到收到第一条 upload 进度之间，连续 15 分钟
 * 没有任何消息才判停摆。
 */
const EXPORT_SILENCE_TIMEOUT_MS = 15 * 60_000;

/** 还不知道插件版本时，等它重发文档上下文最多这么久（一问一答，不属于上传进度） */
const CONTEXT_WAIT_MS = 15_000;

/** 请求发出后插件走到哪一段：start = 还没收到第一条进度；export / upload 取自进度消息的 phase */
type SilencePhase = "start" | "export" | "upload";

function silenceTimeoutMs(phase: SilencePhase): number {
  return phase === "export" ? EXPORT_SILENCE_TIMEOUT_MS : PROGRESS_SILENCE_TIMEOUT_MS;
}

const UNSUPPORTED_MESSAGE =
  "当前 Word 插件版本不支持导出文档，请升级插件后再试；也可以在网页端直接上传 .docx 文件检查";

/** 插件在导出这一步就失败、还没有碰网络的 code；其余一律算上传失败 */
const EXPORT_STAGE_CODES = new Set([
  "no_document",
  "document_switched",
  "unsupported_format",
  "encrypted",
  "export_failed",
  "too_large",
  "upload_url_not_allowed",
  "invalid_request",
  "busy",
]);

const EXPORT_METHODS: readonly BlindDocumentExportMethod[] = ["save_copy_as", "file_copy", "clipboard_snapshot"];

function kindForCode(code: string): BlindDocumentUploadErrorKind {
  if (code === "cancelled") return "cancelled";
  if (code === "timeout") return "timeout";
  if (EXPORT_STAGE_CODES.has(code)) return "export_failed";
  return "upload_failed";
}

function cancelledError() {
  return new BlindDocumentUploadError("cancelled", "已取消上传", "cancelled");
}

function toUploadError(error: unknown): BlindDocumentUploadError {
  return error instanceof BlindDocumentUploadError
    ? error
    : new BlindDocumentUploadError("upload_failed", "读取插件返回的结果失败，请重试", "invalid_response");
}

function readSuccess(payload: Record<string, unknown>): BlindDocumentUploadSuccess {
  const data = (payload.data || {}) as Record<string, unknown>;
  const uploaded = (data.document || {}) as Partial<BlindCheckDocument>;
  if (typeof uploaded.id !== "string" || !uploaded.id) {
    throw new BlindDocumentUploadError("upload_failed", "插件没有带回文档编号，请重试", "invalid_response");
  }
  const method = String(data.export_method || "");
  return {
    document: uploaded as BlindCheckDocument,
    fileName: String(data.file_name || ""),
    fileSize: Number(data.file_size) || 0,
    // 导出方式认不出来时按最保守的一种对待（fidelityExact 只认显式的 true）
    exportMethod: (EXPORT_METHODS as readonly string[]).includes(method) ? (method as BlindDocumentExportMethod) : "clipboard_snapshot",
    fidelityExact: data.fidelity_exact === true,
    raw: data,
  };
}

interface PendingEntry {
  resolve: (value: BlindDocumentUploadSuccess) => void;
  reject: (reason: BlindDocumentUploadError) => void;
  /** 上传请求是否已经发给插件（等文档上下文确认能力的那一会儿还没发） */
  started: boolean;
  start: () => void;
  /** 静默计时器：距上一条插件消息满 silenceTimeoutMs(phase) 还没有下一条就判停摆 */
  timer: number;
  phase: SilencePhase;
  onProgress?: (progress: BlindDocumentUploadProgress) => void;
  detachAbort?: () => void;
}

interface VstoWebView {
  postMessage: (value: unknown) => void;
  addEventListener: (type: string, listener: (event: MessageEvent) => void) => void;
  removeEventListener: (type: string, listener: (event: MessageEvent) => void) => void;
}

function webview(): VstoWebView | null {
  return (window as Window & { chrome?: { webview?: VstoWebView } }).chrome?.webview || null;
}

function newRequestId(): string {
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `docupload-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

export function useBlindCheckDocumentExport() {
  /** 插件在文档上下文里声明了导出上传能力才为 true；没收到过上下文时也为 false（见 capabilityKnown） */
  const supported = ref(false);
  /** 是否收到过插件的文档上下文；false 时 supported 不可信，exportAndUpload 会先向插件确认 */
  const capabilityKnown = ref(false);
  const exporting = ref(false);
  const progress = ref<BlindDocumentUploadProgress | null>(null);

  const pending = new Map<string, PendingEntry>();
  let listener: ((event: MessageEvent) => void) | null = null;

  function post(message: Record<string, unknown>) {
    webview()?.postMessage(message);
  }

  function settle(requestId: string, entry: PendingEntry, run: () => void) {
    pending.delete(requestId);
    window.clearTimeout(entry.timer);
    entry.detachAbort?.();
    exporting.value = pending.size > 0;
    run();
  }

  /** 静默超时文案：还在等能力确认、请求刚发出、导出段、上传段各说各的。 */
  function timeoutError(entry: PendingEntry): BlindDocumentUploadError {
    if (!entry.started) {
      return new BlindDocumentUploadError(
        "timeout",
        "Word 插件长时间没有响应，请确认 Word/WPS 没有弹出对话框遮挡后重试",
      );
    }
    if (entry.phase === "export") {
      return new BlindDocumentUploadError(
        "timeout",
        "导出文档副本一直没有完成，已停止。Word/WPS 若弹出了对话框请先关闭；文档很大时可以先另存为 .docx，再到网页端上传检查",
      );
    }
    return new BlindDocumentUploadError(
      "timeout",
      `上传中断，请重试（Word 插件已连续 ${PROGRESS_SILENCE_TIMEOUT_MS / 1000} 秒没有任何进度；请确认 Word/WPS 没有弹出对话框遮挡、网络正常）`,
    );
  }

  /**
   * 静默计时（进度活性判定）：距上一条插件消息满阈值还没等到下一条，就判停摆并通知插件取消（它会删掉
   * 临时副本）。阈值按插件走到哪一段取：请求刚发出 120 秒、导出段 15 分钟、上传段 120 秒；
   * 等能力确认那一会儿用 CONTEXT_WAIT_MS 这个单独的短等待。
   */
  function armSilenceTimer(requestId: string, entry: PendingEntry, waitMs = silenceTimeoutMs(entry.phase)) {
    window.clearTimeout(entry.timer);
    entry.timer = window.setTimeout(() => {
      if (!pending.has(requestId)) return;
      if (entry.started) post({ type: CANCEL_TYPE, request_id: requestId });
      settle(requestId, entry, () => entry.reject(timeoutError(entry)));
    }, waitMs);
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

    if (type === CONTEXT_TYPE) {
      if (payload.success === false || payload.error) return;
      const data = (payload.data || {}) as Record<string, unknown>;
      supported.value = data[CAPABILITY_FIELD] === true;
      capabilityKnown.value = true;
      // 还在等能力确认的那些请求：新插件现在发上传请求，旧插件直接按不支持收尾
      for (const [requestId, entry] of pending) {
        if (entry.started) continue;
        if (supported.value) {
          entry.started = true;
          entry.start();
          armSilenceTimer(requestId, entry);
        } else {
          settle(requestId, entry, () =>
            entry.reject(new BlindDocumentUploadError("unsupported", UNSUPPORTED_MESSAGE)),
          );
        }
      }
      return;
    }

    const requestId = String(payload.request_id || "");
    const entry = pending.get(requestId);
    if (!entry || !entry.started) return;

    if (type === PROGRESS_TYPE) {
      const phase = payload.phase === "export" ? "export" : "upload";
      const next: BlindDocumentUploadProgress = {
        phase,
        sent: Number(payload.sent) || 0,
        total: Number(payload.total) || 0,
      };
      // 阶段跟着插件走：收到第一条 upload 进度后，静默阈值就从导出段的 15 分钟收到 120 秒
      entry.phase = phase;
      progress.value = next;
      entry.onProgress?.(next);
      armSilenceTimer(requestId, entry);
      return;
    }

    if (type === RESULT_TYPE) {
      if (payload.success !== true) {
        const code = payload.code ? String(payload.code) : "upload_failed";
        const message = payload.error ? String(payload.error) : "插件没有说明失败原因，请重试";
        settle(requestId, entry, () =>
          entry.reject(new BlindDocumentUploadError(kindForCode(code), message, code)),
        );
        return;
      }
      settle(requestId, entry, () => {
        try {
          entry.resolve(readSuccess(payload));
        } catch (error) {
          entry.reject(toUploadError(error));
        }
      });
    }
  }

  /** 让插件导出当前文档并上传。失败抛 BlindDocumentUploadError（按 kind 分流，见类型上的说明）。 */
  function exportAndUpload(options: BlindDocumentUploadOptions = {}): Promise<BlindDocumentUploadSuccess> {
    return new Promise((resolve, reject) => {
      if (!webview()) {
        reject(
          new BlindDocumentUploadError(
            "unsupported",
            "只能在 Word/WPS 的任务窗格里导出当前文档；网页端请直接上传 .docx 文件",
          ),
        );
        return;
      }
      if (capabilityKnown.value && !supported.value) {
        reject(new BlindDocumentUploadError("unsupported", UNSUPPORTED_MESSAGE));
        return;
      }
      const signal = options.signal;
      if (signal?.aborted) {
        reject(cancelledError());
        return;
      }

      let accessToken: string | null = null;
      try {
        accessToken = blindCheckToken();
      } catch {
        accessToken = null;
      }
      if (!accessToken) {
        reject(
          new BlindDocumentUploadError("upload_failed", "未登录或登录已过期，请重新登录后重试", "no_token"),
        );
        return;
      }

      let uploadUrl: string;
      try {
        uploadUrl = blindCheckDocumentUploadUrl();
      } catch {
        uploadUrl = "";
      }
      // 插件只认与页面同源的地址。本机 vite 开发服务器配了跨源的 VITE_API_BASE 时在这里就拦下并给出改法
      if (!uploadUrl || new URL(uploadUrl).origin !== window.location.origin) {
        reject(
          new BlindDocumentUploadError(
            "upload_failed",
            "上传地址与页面不同源，插件不会上传；请把 VITE_API_BASE 配成同源路径（如 /api）",
            "upload_url_not_allowed",
          ),
        );
        return;
      }

      const requestId = newRequestId();
      const entry: PendingEntry = {
        resolve,
        reject,
        started: false,
        start: () => {
          post({
            type: REQUEST_TYPE,
            request_id: requestId,
            upload_url: uploadUrl,
            auth_token: accessToken,
            document_key: options.documentKey ?? null,
            max_bytes: options.maxBytes ?? MAX_UPLOAD_SIZE_BYTES,
          });
        },
        timer: 0,
        phase: "start",
        onProgress: options.onProgress,
      };

      if (signal) {
        const onAbort = () => {
          if (!pending.has(requestId)) return;
          if (entry.started) post({ type: CANCEL_TYPE, request_id: requestId });
          settle(requestId, entry, () => reject(cancelledError()));
        };
        signal.addEventListener("abort", onAbort, { once: true });
        entry.detachAbort = () => signal.removeEventListener("abort", onAbort);
      }

      pending.set(requestId, entry);
      exporting.value = true;
      progress.value = null;
      // 没有固定的绝对时限：只要插件的进度还在来（字节数在涨，或心跳还在），就一直等，见文件顶部两个常量

      if (capabilityKnown.value) {
        entry.started = true;
        entry.start();
        armSilenceTimer(requestId, entry);
      } else {
        // 还不知道插件版本：请它重发文档上下文，据能力声明决定发不发（见 handleMessage）
        post({ type: READY_TYPE });
        armSilenceTimer(requestId, entry, CONTEXT_WAIT_MS);
      }
    });
  }

  /** 取消本 composable 发起的全部在途导出上传：通知插件停止（它会删掉临时副本），页面这边立即按已取消收尾。 */
  function cancel() {
    for (const [requestId, entry] of pending) {
      if (entry.started) post({ type: CANCEL_TYPE, request_id: requestId });
      settle(requestId, entry, () => entry.reject(cancelledError()));
    }
  }

  /** 请插件重发文档上下文，用来确认 supported。等同页面刚打开时发 ready——插件会清掉旧流程
   *  已绑定的工具会话，同一个页面还在跑旧流程时不要调。 */
  function refreshCapability() {
    if (!webview()) return;
    capabilityKnown.value = false;
    post({ type: READY_TYPE });
  }

  // beforeMount 而不是 mounted：保证先于同一组件里 useVstoBridge 在 mounted 时发出的 ready 收到上下文
  onBeforeMount(() => {
    const bridge = webview();
    if (!bridge) return;
    listener = handleMessage;
    bridge.addEventListener("message", handleMessage);
  });

  onUnmounted(() => {
    cancel();
    const bridge = webview();
    if (bridge && listener) bridge.removeEventListener("message", listener);
    listener = null;
  });

  return { supported, capabilityKnown, exporting, progress, exportAndUpload, cancel, refreshCapability };
}
