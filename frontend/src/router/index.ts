import { createRouter, createWebHistory } from "vue-router";
import { useAuthStore } from "@/stores/auth";

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: "/login",
      name: "login",
      component: () => import("@/views/LoginView.vue"),
      meta: { guest: true },
    },
    {
      path: "/vsto/blind-check",
      name: "vsto-blind-check-sso",
      component: () => import("@/views/VstoSsoView.vue"),
      meta: { title: "暗标合规检查" },
    },
    {
      path: "/vsto/bid-draft",
      name: "vsto-bid-draft-sso",
      component: () => import("@/views/VstoSsoView.vue"),
      meta: { title: "AI 标书生成" },
    },
    {
      path: "/vsto/bid-wizard",
      name: "vsto-bid-wizard-sso",
      component: () => import("@/views/VstoSsoView.vue"),
      meta: { title: "标书生成" },
    },
    {
      path: "/vsto/polish",
      name: "vsto-polish-sso",
      component: () => import("@/views/VstoSsoView.vue"),
      meta: { title: "AI 扩写润色" },
    },
    {
      // 独立充值窗口（/vsto/* 页余额条「充值」与 402 提示框经 window.open 唤起）：
      // 充值界面 960px 宽，在窄 TaskPane 内嵌会错位，弹出窗口以完整宽度展示。
      // 不设 requiresAuth（弹窗与任务面板同 profile 共享登录态，缺失时页面内自检提示）。
      path: "/recharge",
      name: "recharge-window",
      component: () => import("@/views/RechargeView.vue"),
      meta: { title: "账户充值" },
    },
    {
      // 分享结果查看页：仍要求登录（meta.requiresAuth 由守卫处理）。
      // 未登录会被守卫带上 redirect 跳到登录页，登录后自动回到本页。
      path: "/shared/:token",
      name: "shared-review",
      component: () => import("@/views/SharedReviewView.vue"),
      meta: { title: "分享的审查结果", requiresAuth: true, hideBreadcrumb: true },
    },
    {
      path: "/",
      redirect: "/home/check",
    },
    {
      path: "/home",
      name: "home",
      redirect: "/home/check",
      component: () => import("@/components/AppLayout.vue"),
      meta: { requiresAuth: true },
      children: [
        {
          path: "",
          name: "home-index",
          redirect: "/home/check",
        },
        {
          path: "check",
          name: "check",
          component: () => import("@/views/CheckView.vue"),
          meta: { title: "标书检查" },
        },
        {
          path: "duplicate-check",
          name: "duplicate-check",
          component: () => import("@/views/DuplicateCheckView.vue"),
          meta: { title: "标书查重" },
        },
        {
          // 暗标检查（方案化流程，任务 08）：确认检查方案 → 上传待检文档 → 开始检查。
          // 插件用的旧流程页面仍是布局之外的 /vsto/blind-check（VstoSsoView）。
          path: "blind-check",
          name: "blind-check",
          component: () => import("@/views/BlindCheckSchemeView.vue"),
          meta: { title: "暗标检查" },
        },
        {
          // 检查报告：可刷新、可直达。任务进行中先显示进度，结束后拉报告。
          path: "blind-check/:taskId",
          name: "blind-check-report",
          component: () => import("@/views/BlindCheckReportView.vue"),
          meta: { title: "暗标检查报告", parentName: "blind-check" },
        },
        {
          path: "history",
          name: "history",
          component: () => import("@/views/HistoryView.vue"),
          meta: { title: "历史标书" },
        },
        {
          path: "knowledge",
          name: "knowledge",
          component: () => import("@/views/KnowledgeView.vue"),
          meta: { title: "知识库" },
        },
        {
          path: "profile",
          name: "profile-center",
          component: () => import("@/views/ProfileCenterView.vue"),
          meta: { title: "用户中心" },
        },
        {
          path: "projects/:id/review",
          name: "review-timeline",
          component: () => import("@/views/ReviewTimelineView.vue"),
          meta: { title: "审查时间线", parentName: "history", interiorOnly: true },
        },
        {
          path: "projects/:id/review-execution",
          name: "review-execution",
          component: () => import("@/views/ReviewExecutionView.vue"),
          meta: { hideBreadcrumb: true },
        },
        {
          path: "projects/:id/duplicate-execution",
          name: "duplicate-execution",
          component: () => import("@/views/ReviewExecutionView.vue"),
          meta: { hideBreadcrumb: true, taskType: "duplicate" },
        },
        {
          path: "projects/:id/results",
          name: "review-results",
          component: () => import("@/views/ResultsView.vue"),
          meta: {
            title: "审查结果",
            resolveParentName: (to) =>
              to.query.from === "experience" ? "experience-dashboard" : "history",
          },
        },
        {
          path: "projects/:id/duplicate-results",
          name: "duplicate-results",
          component: () => import("@/views/DuplicateResultsView.vue"),
          meta: { title: "查重结果", parentName: "history" },
        },
        {
          path: "projects/:id/documents/:documentId/artifacts",
          name: "document-artifacts",
          component: () => import("@/views/DocumentArtifactsView.vue"),
          meta: { title: "文档解析诊断", parentName: "history", interiorOnly: true },
        },
        {
          path: "document-artifacts/:documentId",
          name: "draft-document-artifacts",
          component: () => import("@/views/DocumentArtifactsView.vue"),
          meta: { title: "文档解析诊断", parentName: "history", interiorOnly: true },
        },
        {
          path: "experience",
          name: "experience-dashboard",
          component: () => import("@/views/ExperienceDashboard.vue"),
          meta: { title: "标书复盘", interiorOnly: true },
        },
        {
          path: "announcements",
          name: "announcement-manage",
          component: () => import("@/views/AnnouncementManageView.vue"),
          meta: { title: "系统公告", interiorOnly: true },
        },
        {
          path: "system-status",
          name: "system-status",
          component: () => import("@/views/SystemStatusView.vue"),
          meta: { title: "系统状态", interiorOnly: true },
        },
      ],
    },
  ],
});

router.beforeEach(async (to, _from, next) => {
  const authStore = useAuthStore();

  if (!authStore.initialized) {
    await authStore.initialize();
  }

  if (to.meta.requiresAuth && !authStore.isAuthenticated) {
    // 携带原目标地址，登录成功后跳回（分享链接未登录场景的关键闭环）。
    next({ name: "login", query: { redirect: to.fullPath } });
  } else if (to.meta.guest && authStore.isAuthenticated && !to.query.ssoTicket) {
    // 带 ssoTicket 时不弹回：插件外链登录页必须先兑换票据——身份权威是
    // 插件当前账号，不是浏览器里可能过期的旧 token（见 LoginView tryVstoSso）。
    next("/home/check");
  } else if (to.meta.interiorOnly && !authStore.isInteriorUser) {
    next("/home/check");
  } else {
    next();
  }
});

export default router;
