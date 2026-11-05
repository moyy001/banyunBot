<script setup lang="ts">
import { computed } from "vue";
import { useTaskList } from "./useOverview";
import { useRoute, useRouter } from "vue-router";
const route = useRoute();
const router = useRouter();
const props = defineProps<{
  modelValue?: number;
  tasks: any[];
  loading?: boolean;
  dirty?: boolean;
  busy?: boolean;
  hideRefresh?: boolean;
  failed?: boolean;
  emptyMessage?: string;
}>();
const {
  data: choices,
  loading: choicesLoading,
  query,
  page,
  refresh: refreshChoices
} = useTaskList({
  selectedId: () => props.modelValue,
  poll: false
});
const options = computed(() => {
  const values = choices.value?.items || [];
  const selected =
    choices.value?.selected ||
    props.tasks.find(task => task.id === props.modelValue);
  return selected && !values.some(task => task.id === selected.id)
    ? [selected, ...values]
    : values;
});
function searchTasks(value: string) {
  query.value = value;
}
defineEmits(["update:modelValue", "refresh", "discard", "retry"]);
const sections = [
  { path: "/tasks/settings", label: "搬运策略" },
  { path: "/notifications/settings", label: "通知" },
  { path: "/tasks/failures", label: "失败与补搬" },
  { path: "/tasks/audits", label: "核对记录" }
];
const content = [
  { path: "/content/text", label: "文字替换" },
  { path: "/content/filter", label: "屏蔽词与触发词" },
  { path: "/content/lines", label: "删行替换" },
  { path: "/content/suffix", label: "后缀文案" },
  { path: "/content/links", label: "屏蔽链接" },
  { path: "/content/mentions", label: "删除 @用户" },
  { path: "/content/images", label: "图片检测" },
  { path: "/content/preview", label: "处理预览" }
];
function navigate(path: string) {
  if (props.modelValue)
    router.push({ path, query: { task: String(props.modelValue) } });
}
</script>
<template>
  <div class="task-context mb-5">
    <div class="flex flex-wrap items-center gap-3 mb-3">
      <span class="font-medium">当前搬运任务</span>
      <el-select
        aria-label="当前搬运任务"
        :model-value="modelValue"
        :loading="choicesLoading"
        :disabled="busy"
        placeholder="选择来源 → 接收绑定"
        filterable
        remote
        :remote-method="searchTasks"
        :reserve-keyword="false"
        class="task-select"
        @visible-change="visible => visible && refreshChoices(true)"
        @update:model-value="$emit('update:modelValue', $event)"
      >
        <el-option
          v-for="task in options"
          :key="task.id"
          :value="task.id"
          :label="`#${task.id} ${task.source} → ${task.target}`"
        />
        <template #footer>
          <div class="flex items-center justify-between gap-2">
            <el-button
              size="small"
              :disabled="page <= 1 || choicesLoading"
              @click.stop="page--"
              >上一页</el-button
            >
            <span class="text-xs"
              >第 {{ page }} 页 · 共 {{ choices?.total || 0 }} 项</span
            >
            <el-button
              size="small"
              :disabled="!choices?.has_more || choicesLoading"
              @click.stop="page++"
              >下一页</el-button
            >
          </div>
        </template>
      </el-select>
      <el-tag v-if="dirty" type="warning">有未保存修改</el-tag>
      <el-button
        v-if="!hideRefresh"
        :loading="loading"
        :disabled="!modelValue || busy || dirty"
        @click="$emit('refresh')"
        >刷新设置</el-button
      >
      <el-button
        v-if="dirty"
        :disabled="busy || loading"
        type="warning"
        plain
        @click="$emit('discard')"
        >放弃修改</el-button
      >
    </div>
    <div v-if="modelValue" class="flex flex-wrap items-center gap-2">
      <el-button
        v-for="section in sections.slice(0, 1)"
        :key="section.path"
        size="small"
        :type="route.path === section.path ? 'primary' : 'default'"
        :disabled="busy"
        @click="navigate(section.path)"
        >{{ section.label }}</el-button
      >
      <el-dropdown trigger="click" :disabled="busy" @command="navigate">
        <el-button
          size="small"
          :type="route.path.startsWith('/content/') ? 'primary' : 'default'"
          :disabled="busy"
          >内容处理 ▾</el-button
        >
        <template #dropdown
          ><el-dropdown-menu
            ><el-dropdown-item
              v-for="item in content"
              :key="item.path"
              :command="item.path"
              :disabled="route.path === item.path"
              >{{ item.label }}</el-dropdown-item
            ></el-dropdown-menu
          ></template
        >
      </el-dropdown>
      <el-button
        v-for="section in sections.slice(1)"
        :key="section.path"
        size="small"
        :type="route.path === section.path ? 'primary' : 'default'"
        :disabled="busy"
        @click="navigate(section.path)"
        >{{ section.label }}</el-button
      >
      <el-button size="small" :disabled="busy" @click="navigate('/tasks/index')"
        >返回任务列表</el-button
      >
    </div>
    <el-empty
      v-if="!tasks.length && !loading"
      :description="
        failed
          ? '任务列表暂时无法加载，请重试。'
          : emptyMessage || '暂无搬运任务，先添加频道并建立来源 → 接收绑定'
      "
    >
      <el-button :disabled="busy" @click="$emit('retry')"
        >重新加载任务</el-button
      >
      <el-button
        v-if="!emptyMessage"
        type="primary"
        @click="router.push('/tasks/receivers')"
        >前往频道绑定</el-button
      >
    </el-empty>
    <el-alert
      v-if="route.query.task && !modelValue && tasks.length && !loading"
      type="warning"
      :closable="false"
      title="链接中的任务不存在或已删除，请返回任务列表重新选择。"
    >
      <el-button link type="primary" @click="router.push('/tasks/index')"
        >查看任务列表</el-button
      >
    </el-alert>
    <el-skeleton v-if="loading && !modelValue" :rows="4" :animated="false" />
  </div>
</template>
<style scoped>
.task-context {
  padding-bottom: 16px;
  border-bottom: 1px solid var(--el-border-color-lighter);
}
.task-select {
  width: min(460px, 100%);
}
.task-context .el-button + .el-button {
  margin-left: 0;
}
</style>
