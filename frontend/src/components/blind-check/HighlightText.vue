<script setup lang="ts">
/**
 * 暗标检查（方案化流程）· 模糊搜索的命中高亮（任务 40）：一段文字按命中区间切开之后，命中的部分用 <mark> 标出来。
 * ``parts`` 由 ``api/blindCheckOfficialScheme.ts`` 的 ``splitBySpans`` 切好（官方方案列表接口给的区间是原文下标）。
 */
import type { TextPart } from "@/api/blindCheckOfficialScheme";

defineProps<{ parts: TextPart[] }>();
</script>

<template>
  <template v-for="(part, index) in parts" :key="index">
    <mark v-if="part.hit" class="search-hit">{{ part.text }}</mark>
    <template v-else>{{ part.text }}</template>
  </template>
</template>

<style scoped>
.search-hit {
  padding: 0 1px;
  border-radius: 2px;
  background: #ffe58f;
  color: inherit;
  font-weight: 600;
}
</style>
