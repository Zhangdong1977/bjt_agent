<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import { useBillingStore } from '@/stores/billing'
import { useAnnouncementStore } from '@/stores/announcement'
import AppSidebar from './AppSidebar.vue'
import AppBreadcrumb from './AppBreadcrumb.vue'
import PurchaseModal from './billing/PurchaseModal.vue'
import AnnouncementPopup from './announcement/AnnouncementPopup.vue'
import AnnouncementInbox from './announcement/AnnouncementInbox.vue'
import AnnouncementMarquee from './announcement/AnnouncementMarquee.vue'
import logoUrl from '@/assets/images/ui/common-logo-black.png'
import { getOfficialSiteUrl } from '@/utils/externalLinks'
import iconWallet from '@/assets/images/ui/metric-icon-wallet.png'
import iconPoints from '@/assets/images/ui/metric-icon-points.png'
import iconCart from '@/assets/images/ui/common-icon-cart-full.png'
import iconUser from '@/assets/images/ui/common-icon-user.png'
import wecomQrcode from '@/assets/images/ui/common-wecom-qrcode.jpg'

const router = useRouter()
const authStore = useAuthStore()
const billingStore = useBillingStore()
const announcementStore = useAnnouncementStore()
const rechargeOpen = ref(false)
const contactOpen = ref(false)
const inboxOpen = ref(false)
const marqueeVisible = ref(false)

onMounted(() => {
  void billingStore.fetchFeatures()
  void billingStore.remindLowBalance('login')
  // 拉取未读公告：驱动顶栏角标 + 自动弹窗
  void announcementStore.initialize()
})

function logout() {
  authStore.logout()
  billingStore.reset()
  announcementStore.reset()
  router.push({ name: 'login' })
}

function goProfile() {
  router.push({ name: 'profile-center' })
}

function goOfficialSite() {
  // 经 externalLinks 取值：预发布按当前 host 推导（10.0.3.23 → 运营平台入口），
  // 不硬编码生产官网地址，避免预发布产物泄漏生产链接（07 §7.6 门禁）
  window.open(getOfficialSiteUrl(), '_blank', 'noopener')
}

// 千分位格式化（积分/豆统一取整，不显示小数），与 BlindCheckView 的 formatMetric 保持一致
function formatMetric(value: number) {
  return new Intl.NumberFormat('zh-CN').format(Math.round(value || 0))
}
</script>

<template>
  <a-layout class="app-layout" :class="{ 'has-marquee': marqueeVisible }">
    <!-- 顶部系统公告跑马灯：无公告时整条隐藏，--marquee-h 回落为 0，布局自动复位 -->
    <AnnouncementMarquee variant="bar" v-model:visible="marqueeVisible" />
    <!-- 顶部品牌色条 -->
    <div class="brand-bar"></div>

    <a-layout-header class="app-header">
      <div class="header-left">
        <img :src="logoUrl" alt="标书审查智能体" class="header-logo" />
      </div>

      <div class="header-right">
        <div class="account-strip" :aria-label="billingStore.privateCloud ? '企业剩余次数' : '账户余额'">
          <template v-if="billingStore.privateCloud">
            <span
              class="metric metric--pill metric--points"
              :style="{ '--pill-icon': `url(${iconWallet})` }"
              title="AI 剩余次数（企业共享次数池，检查/查重/暗标/生成/润色等每个任务消耗 1 次）"
            >
              <span class="metric-value">AI 剩余 {{
                billingStore.loading && !billingStore.wallet
                  ? '--'
                  : formatMetric(billingStore.rechargeBalance)
              }} 次</span>
            </span>
            <span
              class="metric metric--pill metric--points"
              :style="{ '--pill-icon': `url(${iconPoints})` }"
              title="OCR 剩余次数（企业共享次数池，每次图片文字识别消耗 1 次）"
            >
              <span class="metric-value">OCR 剩余 {{
                billingStore.loading && !billingStore.wallet
                  ? '--'
                  : formatMetric(billingStore.giftBalance)
              }} 次</span>
            </span>
            <span
              v-if="billingStore.parseRemaining !== null"
              class="metric metric--pill metric--points"
              :style="{ '--pill-icon': `url(${iconPoints})` }"
              title="解析剩余次数（经发：解析原值隐藏，显示与 AI 剩余次数一致）"
            >
              <span class="metric-value">解析剩余 {{
                billingStore.loading && !billingStore.wallet
                  ? '--'
                  : formatMetric(billingStore.rechargeBalance)
              }} 次</span>
            </span>
          </template>
          <span
            v-if="!billingStore.privateCloud"
            class="metric metric--pill metric--points"
            :style="{ '--pill-icon': `url(${iconWallet})` }"
            title="账户可用积分余额（有效订单剩余之和）"
          >
            <span class="metric-value">{{
              billingStore.loading && !billingStore.wallet
                ? '--'
                : formatMetric(billingStore.balanceWen)
            }}积分</span>
          </span>
          <span
            v-if="!billingStore.privateCloud"
            class="metric metric--pill metric--points"
            :style="{ '--pill-icon': `url(${iconPoints})` }"
            title="账户豆"
          >
            <span class="metric-value">{{
              billingStore.loading && !billingStore.wallet
                ? '--'
                : formatMetric(billingStore.points)
            }}豆</span>
          </span>
          <span v-if="!billingStore.privateCloud" class="metric metric--cart" title="购物车">
            <img :src="iconCart" alt="" />
          </span>
        </div>
        <button v-if="!billingStore.privateCloud" class="recharge-btn" @click="rechargeOpen = true">立即充值</button>
        <button class="outline-btn" @click="goOfficialSite">前往官网</button>
        <button class="outline-btn" @click="contactOpen = true">联系我们</button>
        <a-badge
          :count="announcementStore.unreadCount"
          :overflow-count="99"
          :offset="[-4, 4]"
        >
          <button class="inbox-btn" title="系统公告" @click="inboxOpen = true">
            <svg viewBox="0 0 1024 1024" width="20" height="20" aria-hidden="true">
              <path
                fill="currentColor"
                d="M512 928c45.1 0 81.7-36.6 81.7-81.7H430.3c0 45.1 36.6 81.7 81.7 81.7zm253.4-244.3V482.2c0-127.5-84.9-233.9-209.5-262.6v-28.4c0-34.5-28-62.5-62.5-62.5s-62.5 28-62.5 62.5v28.4c-124.6 28.7-209.5 135.1-209.5 262.6v201.5L136 755.1v41.7h752v-41.7l-85.6-71.4zM768 728H256v-12.8l62.4-52.1V482.2c0-97.3 60.4-180.5 150.9-206.9l55.5-16.1v-63.4l1.4-.4 1.4.4v63.4l55.5 16.1c90.5 26.4 150.9 109.6 150.9 206.9v180.9L768 715.2V728z"
              />
            </svg>
          </button>
        </a-badge>
        <div class="header-divider"></div>
        <button class="profile-btn" @click="goProfile">
          <img :src="iconUser" alt="" />
          <span>{{ authStore.user?.nickname || authStore.user?.username }}</span>
        </button>
        <button class="logout-btn" @click="logout">退出</button>
      </div>
    </a-layout-header>

    <a-layout class="app-body">
      <a-layout-sider width="220" class="app-sider" :trigger="null">
        <AppSidebar />
      </a-layout-sider>
      <a-layout-content class="app-content">
        <AppBreadcrumb />
        <router-view />
      </a-layout-content>
    </a-layout>
    <PurchaseModal v-model:open="rechargeOpen" @paid="billingStore.fetchWallet" />
    <AnnouncementPopup />
    <AnnouncementInbox v-model:open="inboxOpen" />
    <a-modal
      :open="contactOpen"
      title="联系我们"
      :footer="null"
      width="360px"
      :destroy-on-close="false"
      @cancel="contactOpen = false"
    >
      <div class="contact-modal">
        <img :src="wecomQrcode" alt="企业微信二维码" class="contact-qrcode" />
        <p class="contact-tip">扫码添加专属客服企微，获取专属服务</p>
      </div>
    </a-modal>
  </a-layout>
</template>

<style scoped>
.app-layout {
  min-height: 100vh;
  background: #f5f7fa;
  /* 顶部跑马灯高度：有公告时 32px，无公告 0（布局回落，向后兼容） */
  --marquee-h: 0px;
}
.app-layout.has-marquee {
  --marquee-h: 32px;
}

/* 顶部 2px 品牌色条 */
.brand-bar {
  height: 2px;
  background: linear-gradient(90deg, #D7041A, #B80015);
  position: fixed;
  top: var(--marquee-h);
  left: 0;
  right: 0;
  z-index: 100;
}

.app-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  background: #fff;
  padding: 0 28px;
  height: 64px;
  line-height: 64px;
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.04);
  position: fixed;
  top: calc(2px + var(--marquee-h));
  left: 0;
  right: 0;
  z-index: 99;
  font-family: "Microsoft YaHei", "PingFang SC", Arial, sans-serif;
}

.header-left {
  display: flex;
  align-items: center;
  gap: 40px;
}

.header-logo {
  flex-shrink: 0;
  width: 110px;
  height: auto;
  object-fit: contain;
}

.header-right {
  display: flex;
  align-items: center;
  gap: 16px;
}

.account-strip {
  display: flex;
  align-items: center;
  gap: 14px;
}

.metric {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: default;
  color: #555;
  font-size: 14px;
  font-weight: 500;
}

.metric img {
  width: auto;
  height: 24px;
  object-fit: contain;
}

/* 仅使用图片绘制背景；容器随文字变宽，背景图同步拉伸，避免额外胶囊与图片重叠。 */
.metric--pill {
  height: 32px;
  min-width: 96px;
  box-sizing: border-box;
  padding: 0 14px 0 11px;
  border: 0;
  border-radius: 999px;
  background: linear-gradient(180deg,#fafafa 0%,#fbe3be 9%,#fbe1ba 50%,#fbe3be 91%,#fafafa 100%);
  align-items: center;
  white-space: nowrap;
  cursor: default;
}

/* 图标走 ::before 固定尺寸：胶囊随文字变宽时图标不再被拉伸（旧方案背景图 100% 100% 拉伸导致图标压字） */
.metric--pill::before {
  content: "";
  width: 19px;
  height: 22px;
  flex: 0 0 19px;
  background: var(--pill-icon) center/contain no-repeat;
}

.metric--cart {
  cursor: pointer;
}

.metric--cart img {
  width: 22px;
  height: 21px;
}

.metric-value {
  color: #333;
}

.recharge-btn {
  height: 34px;
  line-height: 34px; /* 覆盖从 .app-header 继承的 64px，使文字垂直居中 */
  padding: 0 18px;
  border: 0;
  border-radius: 6px;
  background: linear-gradient(90deg, #D7041A 0%, #B80015 100%);
  color: #fff;
  cursor: pointer;
  font-family: inherit; /* 只继承字体族，避免 font 简写连带重置 line-height */
  font-size: 13px;
  font-weight: 500;
  letter-spacing: 1px;
  box-shadow: 0 4px 12px rgba(215, 4, 26, 0.28);
  transition: filter 0.2s ease, transform 0.1s ease;
}

.recharge-btn:hover {
  filter: brightness(1.06);
}

.recharge-btn:active {
  transform: scale(0.98);
}

/* 白底红边按钮：前往官网 / 联系我们，配色与主色调一致 */
.outline-btn {
  height: 34px;
  line-height: 34px;
  padding: 0 16px;
  border: 1px solid #D7041A;
  border-radius: 6px;
  background: #fff;
  color: #D7041A;
  cursor: pointer;
  font-family: inherit;
  font-size: 13px;
  font-weight: 500;
  letter-spacing: 1px;
  transition: background 0.2s ease, color 0.2s ease, transform 0.1s ease;
}

.outline-btn:hover {
  background: #D7041A;
  color: #fff;
}

.outline-btn:active {
  transform: scale(0.98);
}

/* 联系我们企微二维码弹窗 */
.contact-modal {
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 8px 0 4px;
}

.contact-qrcode {
  width: 100%;
  max-width: 280px;
  height: auto;
  object-fit: contain;
}

.contact-tip {
  margin: 16px 0 0;
  color: #555;
  font-size: 14px;
  text-align: center;
}

.header-divider {
  width: 1px;
  height: 22px;
  background: #e4e6f1;
}

/* 系统公告铃铛 */
.inbox-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  padding: 0;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: #666;
  cursor: pointer;
  transition: background 0.2s ease, color 0.2s ease;
}

.inbox-btn:hover {
  background: #fff5f6;
  color: #d7041a;
}

.profile-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 34px;
  padding: 0 4px;
  border: 0;
  background: transparent;
  color: #555;
  cursor: pointer;
  font-family: inherit;
  font-size: 14px;
  transition: color 0.2s ease;
}

.profile-btn img {
  width: 22px;
  height: 22px;
  object-fit: contain;
}

.profile-btn:hover {
  color: #D7041A;
}

.logout-btn {
  background: none;
  border: none;
  color: #999;
  font-size: 13px;
  cursor: pointer;
  padding: 4px 8px;
  transition: color 0.2s ease;
  font-family: inherit;
}

.logout-btn:hover {
  color: #D7041A;
}

.app-body {
  margin-top: calc(66px + var(--marquee-h)); /* 64px header + 2px brand bar + 跑马灯 */
}

.app-sider {
  background: #fff;
  position: fixed;
  top: calc(66px + var(--marquee-h));
  left: 0;
  bottom: 0;
  overflow-y: auto;
  border-right: 1px solid #f0f0f0;
}

.app-content {
  margin-left: 220px;
  padding: 24px;
  background: #f5f7fa;
  min-height: calc(100vh - 66px - var(--marquee-h));
  overflow: auto;
}

@media (max-width: 991px) {
  .app-content {
    margin-left: 0;
    padding: 16px;
  }

  .app-sider {
    display: none;
  }

  .account-strip {
    gap: 10px;
  }

  /* 胶囊与图标同步缩小。 */
  .metric--pill {
    height: 28px;
    min-width: 84px;
    padding: 0 10px 0 9px;
    font-size: 13px;
  }

  .metric--pill::before {
    width: 16px;
    height: 19px;
    flex-basis: 16px;
  }
}

@media (max-width: 767px) {
  .header-left {
    gap: 12px;
  }

  .header-logo {
    width: 88px;
  }

  .recharge-btn {
    padding: 0 12px;
  }

  .outline-btn {
    padding: 0 12px;
  }
}
</style>
