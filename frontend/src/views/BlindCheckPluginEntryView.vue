<script setup lang="ts">
/**
 * 插件面板暗标检查的分流入口（任务 23）：/vsto/blind-check 完成 SSO 之后由 VstoSsoView 挂载本组件。
 *
 * 按插件的能力声明决定进哪条流程：
 * - 文档上下文里带 ``supports_document_upload === true``（新插件）→ 新的方案化流程 BlindCheckPluginView；
 * - 上下文里没有这个声明（旧插件）→ 旧流程页 BlindCheckView，行为与线上一致；
 * - 等了 CAPABILITY_WAIT_MS 还没拿到上下文（桥异常、插件卡住）→ 按旧插件处理。
 *
 * 文档上下文只在页面发 ``bjt.vsto.ready`` 时下发，所以这里进页面先发一次。此时本页还没有任何旧流程
 * 组件挂载、没有绑定工具会话，发 ready 没有副作用（ready 会让插件清掉已绑定的工具会话——那是进旧流程页
 * 之后才需要顾忌的事）。超时后进了旧流程、上下文才姗姗来迟时不再切换：旧流程页已经在绑定会话了。
 */
import { onMounted, onUnmounted, ref, watch } from "vue";
import BlindCheckView from "@/views/BlindCheckView.vue";
import BlindCheckPluginView from "@/views/BlindCheckPluginView.vue";
import { useBlindCheckDocumentExport } from "@/composables/useBlindCheckDocumentExport";
import logoUrl from "@/assets/images/ui/common-logo-black.png";

/** 等插件声明能力的时间：旧插件回上下文通常不到 1 秒；超大文档算页数会慢一些 */
const CAPABILITY_WAIT_MS = 6_000;
const READY_TYPE = "bjt.vsto.ready";

type FlowMode = "checking" | "new" | "legacy";
const mode = ref<FlowMode>("checking");

const { supported, capabilityKnown } = useBlindCheckDocumentExport();

let timer: ReturnType<typeof setTimeout> | null = null;

function decide(next: FlowMode): void {
  if (timer) {
    clearTimeout(timer);
    timer = null;
  }
  mode.value = next;
}

watch(capabilityKnown, (known) => {
  if (!known || mode.value !== "checking") return;
  decide(supported.value ? "new" : "legacy");
});

onMounted(() => {
  const webview = (window as Window & { chrome?: { webview?: { postMessage: (value: unknown) => void } } }).chrome
    ?.webview;
  if (!webview) {
    // 没有 WebView2 桥：SSO 壳到不了 ready，这里只是兜底
    decide("legacy");
    return;
  }
  webview.postMessage({ type: READY_TYPE });
  timer = setTimeout(() => {
    timer = null;
    if (mode.value === "checking") mode.value = "legacy";
  }, CAPABILITY_WAIT_MS);
});

onUnmounted(() => {
  if (timer) clearTimeout(timer);
  timer = null;
});
</script>

<template>
  <BlindCheckPluginView v-if="mode === 'new'" />
  <BlindCheckView v-else-if="mode === 'legacy'" />
  <main v-else class="plugin-entry">
    <div class="brand-line" />
    <section class="plugin-entry-card" role="status" aria-live="polite">
      <img :src="logoUrl" alt="标书审查智能体" class="plugin-entry-logo">
      <div class="spinner" aria-hidden="true" />
      <h1>暗标合规检查</h1>
      <p>正在确认 Word 插件版本…</p>
    </section>
  </main>
</template>

<style scoped>
.plugin-entry {
  display: flex;
  min-height: 100vh;
  align-items: center;
  justify-content: center;
  background: #f5f5f5;
  font-family: "Microsoft YaHei", sans-serif;
}

.brand-line {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  height: 3px;
  background: linear-gradient(90deg, #d7041a, #b80015);
}

.plugin-entry-card {
  width: min(420px, calc(100vw - 28px));
  padding: 28px 24px;
  text-align: center;
  background: #fff;
  border: 1px solid #e8e8e8;
  border-top: 3px solid #d7041a;
  border-radius: 12px;
  box-shadow: 0 8px 28px rgba(40, 28, 30, 0.08);
}

.plugin-entry-logo {
  width: 112px;
  height: auto;
  margin: 0 auto 14px;
  object-fit: contain;
}

.plugin-entry h1 {
  margin: 12px 0 6px;
  color: #222;
  font-size: 20px;
}

.plugin-entry p {
  margin: 0;
  color: #777;
  font-size: 13px;
}

.spinner {
  width: 28px;
  height: 28px;
  margin: 0 auto;
  border: 3px solid #fee7e8;
  border-top-color: #d7041a;
  border-radius: 50%;
  animation: plugin-entry-spin 0.8s linear infinite;
}

@keyframes plugin-entry-spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
