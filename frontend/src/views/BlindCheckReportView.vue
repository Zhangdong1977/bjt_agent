<script setup lang="ts">
/**
 * 暗标检查报告页的页面壳（任务 08）：路由 /home/blind-check/:taskId，可刷新、可直达。
 *
 * 进度、轮询降级、报告加载与各种状态区都在 components/blind-check/BlindCheckReport.vue 里；
 * 这里只把路由参数交给它，并提供「返回」（回到暗标检查第一步）。
 * 插件端页面（任务 23）复用同一个组件，不需要这个壳。
 */
import { computed } from "vue";
import { useRoute, useRouter } from "vue-router";
import BlindCheckReport from "@/components/blind-check/BlindCheckReport.vue";

const route = useRoute();
const router = useRouter();

const taskId = computed(() => {
  const value = route.params.taskId;
  return Array.isArray(value) ? value[0] ?? "" : value ?? "";
});

/** 回到第一步（确认方案）。直达 / 刷新进来时浏览器历史里不一定是本站页面，所以不用 history.back() */
function goBack() {
  router.push({ name: "blind-check" });
}
</script>

<template>
  <div class="blind-check-report-view">
    <BlindCheckReport :task-id="taskId" @back="goBack" />
  </div>
</template>

<style scoped>
.blind-check-report-view {
  display: flex;
  flex-direction: column;
  padding: 20px 24px;
  border-radius: 12px;
  background: #fff;
  min-width: 0;
}

@media (max-width: 767px) {
  .blind-check-report-view {
    padding: 14px 12px;
  }
}
</style>
