/**
 * useBlindCheckStream — 暗标检查任务进度的 SSE（任务 08）。
 *
 * 端点：GET /api/blind-check/tasks/{id}/stream。鉴权走 Authorization 头，所以不能用原生 EventSource
 * （它带不了请求头），改用 fetch 读流——与旧插件页 BlindCheckView 的 listenTask 同一做法。
 * 对外形态照 useSSE（connect / disconnect / isConnected + 几个回调）；useSSE 是审查 / 查重 / 解析页
 * 用的（端点形态不同），不要合并、也不要改它。
 *
 * - 指数退避重连（1 秒 → 30 秒 + 抖动），有上限；重连带 Last-Event-ID，服务端从断点续发；
 * - 假活检测：HTTP 已连通、但一段时间里一个帧都没收到（服务端空闲时每 10 秒发一条 sse_heartbeat）
 *   → 掐掉重连；
 * - 任务到了终态不再重连（shouldStop）；
 * - 组件卸载自动断开；connect 另一个任务时先断开旧的；
 * - 重连耗尽，或 401 / 403 / 404 这类重试也没用的响应 → onPermanentFailure，调用方降级为轮询
 *   （pollBlindCheckTaskUntilTerminal）。
 *
 * 用法：
 *   const stream = useBlindCheckStream({ onEvent, shouldStop, onPermanentFailure })
 *   stream.connect(taskId)
 */

import { onUnmounted, ref } from "vue";
import { getAccessToken } from "@/api/client";
import { blindCheckStreamUrl, getBlindCheckTask } from "@/api/blindCheck";
import type { BlindCheckTask } from "@/api/blindCheck";

const BASE_RECONNECT_DELAY = 1000;
const MAX_RECONNECT_DELAY = 30000;
const DEFAULT_MAX_RECONNECT_ATTEMPTS = 8;
const JITTER_MAX = 500;
/** 服务端空闲时每 10 秒发一条心跳；30 秒里一个帧都没有就当这条连接是假的 */
const DEFAULT_STALE_TIMEOUT = 30000;
/** 重试也没用的响应码：不再重连，直接交给调用方降级 */
const PERMANENT_STATUS = new Set([401, 403, 404]);

/** 流上的一条事件：服务端把事件名并进了 data（{"type": "status", ...}） */
export interface BlindCheckStreamEvent {
  type: string;
  [key: string]: unknown;
}

export type BlindCheckStreamFailure = "exhausted" | "unauthorized" | "not_found";

export interface BlindCheckStreamOptions {
  /** 收到一条事件（心跳 sse_heartbeat 不往外发） */
  onEvent: (event: BlindCheckStreamEvent) => void;
  /** HTTP 连通、开始读流 */
  onOpen?: () => void;
  /** 连接异常断开（不含主动 disconnect）；attempts 是已重连的次数 */
  onError?: (error: unknown, attempts: number) => void;
  /** 重连耗尽，或收到重试也没用的响应：调用方在这里降级为轮询 */
  onPermanentFailure?: (id: string, reason: BlindCheckStreamFailure) => void;
  /** HTTP 已连通但 staleTimeoutMs 里没有任何帧（随后会自动重连） */
  onStale?: (id: string) => void;
  /** 无事件超时；设为 0 关闭检测（默认 30 秒） */
  staleTimeoutMs?: number;
  /** 返回 true = 任务已结束，断开后不再重连 */
  shouldStop?: () => boolean;
  /** 最多重连几次（默认 8） */
  maxReconnectAttempts?: number;
}

// ---------------------------------------------------------------------------
// SSE 帧解析（纯函数）
// ---------------------------------------------------------------------------

/** 找到缓冲区里第一个完整帧的结尾；没有则返回 -1。帧以空行分隔（\n\n 或 \r\n\r\n） */
export function findFrameEnd(buffer: string): number {
  const lf = buffer.indexOf("\n\n");
  const crlf = buffer.indexOf("\r\n\r\n");
  if (lf < 0) return crlf < 0 ? -1 : crlf + 4;
  if (crlf < 0) return lf + 2;
  return crlf < lf ? crlf + 4 : lf + 2;
}

export interface ParsedFrame {
  id: string | null;
  data: string;
}

/** 一帧 → { id, data }。多行 data 用换行拼接；注释行（冒号开头）忽略 */
export function parseFrame(frame: string): ParsedFrame | null {
  let id: string | null = null;
  const dataLines: string[] = [];
  for (const rawLine of frame.split("\n")) {
    const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
    if (line.startsWith("data:")) {
      const value = line.slice(5);
      dataLines.push(value.startsWith(" ") ? value.slice(1) : value);
    } else if (line.startsWith("id:")) {
      id = line.slice(3).trim();
    }
  }
  if (!dataLines.length) return null;
  return { id, data: dataLines.join("\n") };
}

// ---------------------------------------------------------------------------
// 轮询降级（重连耗尽之后）：每几秒读一次任务，直到终态
// ---------------------------------------------------------------------------

/** 任务的终态：完成 / 失败 / 取消 */
export function isBlindCheckTerminal(status: string | null | undefined): boolean {
  return status === "completed" || status === "failed" || status === "cancelled";
}

export const BLIND_CHECK_POLL_INTERVAL_MS = 3000;

export interface BlindCheckPollOptions {
  taskId: string;
  /** 每读到一次任务都会回调；终态那一次也会回调，然后自动停止 */
  onTask: (task: BlindCheckTask) => void;
  /** 连续失败到上限后停止，并回调一次 */
  onError?: (error: unknown) => void;
  intervalMs?: number;
  /** 连续读不到任务的次数上限（默认 5）；读到一次成功就归零 */
  maxConsecutiveErrors?: number;
}

/** 轮询任务直到终态。返回 stop()，组件卸载 / 切换任务时必须调用。 */
export function pollBlindCheckTaskUntilTerminal(options: BlindCheckPollOptions): { stop: () => void } {
  const interval = options.intervalMs ?? BLIND_CHECK_POLL_INTERVAL_MS;
  const maxErrors = options.maxConsecutiveErrors ?? 5;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let stopped = false;
  let errors = 0;

  async function tick(): Promise<void> {
    if (stopped) return;
    try {
      const task = await getBlindCheckTask(options.taskId);
      if (stopped) return;
      errors = 0;
      options.onTask(task);
      if (isBlindCheckTerminal(task.status)) {
        stopped = true;
        return;
      }
    } catch (err) {
      if (stopped) return;
      errors += 1;
      if (errors >= maxErrors) {
        stopped = true;
        options.onError?.(err);
        return;
      }
    }
    if (stopped) return;
    timer = setTimeout(() => {
      timer = null;
      void tick();
    }, interval);
  }

  void tick();
  return {
    stop() {
      stopped = true;
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
    },
  };
}

// ---------------------------------------------------------------------------
// 连接管理
// ---------------------------------------------------------------------------

function isAbortError(error: unknown): boolean {
  return typeof error === "object" && error !== null && (error as { name?: string }).name === "AbortError";
}

export function useBlindCheckStream(options: BlindCheckStreamOptions) {
  const {
    onEvent,
    onOpen,
    onError,
    onPermanentFailure,
    onStale,
    staleTimeoutMs = DEFAULT_STALE_TIMEOUT,
    shouldStop,
    maxReconnectAttempts = DEFAULT_MAX_RECONNECT_ATTEMPTS,
  } = options;

  const isConnected = ref(false);
  const reconnectAttempts = ref(0);

  let controller: AbortController | null = null;
  let currentId: string | null = null;
  /** 最近一条事件的 id：重连时用 Last-Event-ID 头带给服务端，从断点续发 */
  let lastEventId: string | null = null;
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  let staleTimer: ReturnType<typeof setTimeout> | null = null;
  /** connect() / disconnect() 时加一：旧连接的回调据此知道自己已经作废 */
  let generation = 0;

  function clearReconnectTimer(): void {
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
  }

  function clearStaleTimer(): void {
    if (staleTimer !== null) {
      clearTimeout(staleTimer);
      staleTimer = null;
    }
  }

  function closeController(): void {
    if (controller) {
      controller.abort();
      controller = null;
    }
  }

  /** 彻底收尾：关连接、清定时器 */
  function cleanup(): void {
    clearReconnectTimer();
    clearStaleTimer();
    closeController();
    isConnected.value = false;
    currentId = null;
  }

  /** 主动断开：之后不会再重连（任务终态、组件卸载、切换任务） */
  function disconnect(): void {
    generation += 1;
    cleanup();
  }

  function reconnectDelay(): number {
    const delay = Math.min(BASE_RECONNECT_DELAY * 2 ** reconnectAttempts.value, MAX_RECONNECT_DELAY);
    return delay + Math.random() * JITTER_MAX;
  }

  function scheduleReconnect(id: string, gen: number): void {
    if (reconnectAttempts.value >= maxReconnectAttempts) {
      console.warn(`[useBlindCheckStream] ${id}: 重连 ${maxReconnectAttempts} 次仍连不上进度流，改用轮询`);
      cleanup();
      onPermanentFailure?.(id, "exhausted");
      return;
    }
    const delay = reconnectDelay();
    reconnectAttempts.value += 1;
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      if (gen === generation && currentId === id) void open(id, gen);
    }, delay);
  }

  /** 连接断了（服务端收尾 / 假活 / 出错）之后：任务已终态就收工，否则退避重连 */
  function afterDisconnect(id: string, gen: number): void {
    clearStaleTimer();
    closeController();
    isConnected.value = false;
    if (shouldStop?.()) {
      cleanup();
      return;
    }
    scheduleReconnect(id, gen);
  }

  /** 出错。status > 0 表示拿到了 HTTP 响应但不是 2xx */
  function fail(error: unknown, status: number, id: string, gen: number): void {
    const failure = status > 0 ? new Error(`SSE 连接失败（HTTP ${status}）`) : error;
    onError?.(failure, reconnectAttempts.value);
    if (PERMANENT_STATUS.has(status)) {
      cleanup();
      onPermanentFailure?.(id, status === 404 ? "not_found" : "unauthorized");
      return;
    }
    afterDisconnect(id, gen);
  }

  /** 假活检测：连通后这么久没有任何帧，就掐掉重连 */
  function armStale(id: string, gen: number): void {
    clearStaleTimer();
    if (staleTimeoutMs <= 0) return;
    staleTimer = setTimeout(() => {
      staleTimer = null;
      if (gen !== generation || currentId !== id) return;
      onStale?.(id);
      afterDisconnect(id, gen);
    }, staleTimeoutMs);
  }

  /** 一帧：记下事件 id、JSON 解析；心跳只用来证明连接是活的，不往外发 */
  function handleFrame(frame: string, id: string, gen: number): void {
    const parsed = parseFrame(frame);
    if (!parsed) return;
    if (parsed.id) lastEventId = parsed.id;
    let event: BlindCheckStreamEvent | null = null;
    try {
      event = JSON.parse(parsed.data) as BlindCheckStreamEvent;
    } catch {
      return;
    }
    if (!event || typeof event.type !== "string") return;
    // 任何一帧（含心跳）都说明连接是活的：重连计数归零、假活计时重来
    reconnectAttempts.value = 0;
    armStale(id, gen);
    if (event.type === "sse_heartbeat") return;
    onEvent(event);
  }

  /** 建一条连接并读流，直到断开。gen 是它所属的那一代：被 disconnect / 重新 connect 取代后静默退出 */
  async function open(id: string, gen: number): Promise<void> {
    const abort = new AbortController();
    controller = abort;
    let response: Response;
    try {
      const headers: Record<string, string> = { Accept: "text/event-stream" };
      const token = getAccessToken();
      if (token) headers.Authorization = `Bearer ${token}`;
      if (lastEventId) headers["Last-Event-ID"] = lastEventId;
      response = await fetch(blindCheckStreamUrl(id), { headers, signal: abort.signal, cache: "no-store" });
    } catch (err) {
      if (gen !== generation || currentId !== id) return;
      if (isAbortError(err)) return;
      fail(err, 0, id, gen);
      return;
    }
    if (gen !== generation || currentId !== id) {
      abort.abort();
      return;
    }
    if (!response.ok || !response.body) {
      abort.abort();
      fail(null, response.status, id, gen);
      return;
    }
    isConnected.value = true;
    armStale(id, gen);
    onOpen?.();

    const reader = response.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    try {
      for (;;) {
        const { value, done } = await reader.read();
        if (gen !== generation || currentId !== id) return;
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        for (;;) {
          const end = findFrameEnd(buffer);
          if (end < 0) break;
          handleFrame(buffer.slice(0, end), id, gen);
          buffer = buffer.slice(end);
        }
      }
    } catch (err) {
      if (gen !== generation || currentId !== id) return;
      // 假活重启 / 主动断开都会掐掉读流：那里已经处理过，这里不再算一次失败
      if (isAbortError(err)) return;
      fail(err, 0, id, gen);
      return;
    }
    // 服务端或代理把连接关了（EOF）
    afterDisconnect(id, gen);
  }

  /** 开始监听一个任务；之前在听的连接先断开 */
  function connect(taskId: string): void {
    disconnect();
    currentId = taskId;
    lastEventId = null;
    reconnectAttempts.value = 0;
    void open(taskId, generation);
  }

  onUnmounted(() => disconnect());

  return { connect, disconnect, isConnected, reconnectAttempts };
}
