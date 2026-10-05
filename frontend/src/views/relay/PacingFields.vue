<script setup lang="ts">
import { computed } from "vue";
import { pacingProblem } from "./pacingForm";
const props = defineProps<{ modelValue: any; live?: boolean }>();
const problem = computed(() => pacingProblem(props.modelValue, props.live));
const description = computed(() => {
  switch (props.modelValue.mode) {
    case "source_interval":
      return props.live
        ? "实时新帖沿用相邻原帖的时间差，不使用历史时间压缩倍率。"
        : "根据相邻原帖的时间差计算等待；例如原帖相隔 1 小时，倍率 60 时等待 1 分钟，再按最小、最大间隔限制。";
    case "fixed_interval":
      return "以上一批成功发送的时间为起点，等待固定间隔后发送下一批；已过去的等待时间不会重复计算。";
    case "random_interval":
      return "每批从最小到最大间隔之间随机选取等待时间；最大值 0 表示 0 秒，不表示不限。两值相同相当于固定间隔。";
    case "immediate":
      return "不额外安排等待，依次处理并发送；媒体上传和 Telegram 限速仍会影响实际速度。";
    default:
      return "";
  }
});
</script>
<template>
  <el-form-item :label="live ? '实时新帖发送节奏' : '历史旧帖发送节奏'"
    ><el-select v-model="modelValue.mode"
      ><el-option label="按原帖间隔" value="source_interval" /><el-option
        label="固定间隔"
        value="fixed_interval" /><el-option
        label="随机间隔"
        value="random_interval" /><el-option
        label="立即发送"
        value="immediate" /></el-select
  ></el-form-item>
  <p class="pacing-note">{{ description }}</p>
  <el-form-item
    v-if="!live && modelValue.mode === 'source_interval'"
    label="时间压缩倍率"
    ><el-input-number
      v-model="modelValue.speed_factor"
      :min="0.001"
      :max="1000000"
    /><span class="ml-3 text-gray-400">1 表示保持原帖时间差</span></el-form-item
  >
  <el-form-item
    v-if="modelValue.mode === 'fixed_interval'"
    label="批次固定间隔（秒）"
    ><el-input-number
      v-model="modelValue.fixed_delay_seconds"
      :min="0"
      :max="31536000"
  /></el-form-item>
  <template
    v-if="
      (!live && modelValue.mode === 'source_interval') ||
      modelValue.mode === 'random_interval'
    "
  >
    <el-form-item
      :label="
        modelValue.mode === 'random_interval'
          ? '随机最小间隔（秒）'
          : '历史最小间隔（秒）'
      "
      ><el-input-number
        v-model="modelValue.min_delay_seconds"
        :min="0"
        :max="31536000"
    /></el-form-item>
    <el-form-item
      :label="
        modelValue.mode === 'random_interval'
          ? '随机最大间隔（秒）'
          : '历史最大间隔（秒）'
      "
      ><el-input-number
        v-model="modelValue.max_delay_seconds"
        :min="0"
        :max="31536000"
      /><span
        v-if="modelValue.mode === 'source_interval'"
        class="ml-3 text-gray-400"
        >0 表示不限制历史最大间隔</span
      ></el-form-item
    >
  </template>
  <el-alert
    v-if="problem"
    class="mb-4"
    type="warning"
    :closable="false"
    :title="problem"
  />
</template>
<style scoped>
.pacing-note {
  margin: -6px 0 18px;
  color: var(--el-text-color-secondary);
  line-height: 1.7;
}
</style>
