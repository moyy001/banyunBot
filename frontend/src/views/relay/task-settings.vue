<script setup lang="ts">
import { ref, watch } from "vue";
import { useRouter } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import { request, notifyError } from "@/api/relay";
import { useTaskDetails } from "./useTaskDetails";
import TaskPicker from "./TaskPicker.vue";
import PacingFields from "./PacingFields.vue";
import { pacingRequest } from "./pacingForm";
const saving = ref(false);
const configurationConflict = ref(false);
const router = useRouter();
const {
  tasks,
  id,
  data,
  loading,
  failed,
  refreshTasks,
  load,
  dirty,
  markSaved,
  discard
} = useTaskDetails({ editable: data => data.task, busy: () => saving.value });
const savedMode = ref("");
const savedTask = ref<any>();
watch(data, value => {
  configurationConflict.value = false;
  savedMode.value = value?.task.mode || "";
  savedTask.value = value ? JSON.parse(JSON.stringify(value.task)) : undefined;
});
async function save() {
  if (!id.value || !data.value || saving.value || loading.value || !dirty.value)
    return;
  const taskId = id.value;
  const payload = JSON.parse(JSON.stringify(data.value.task));
  saving.value = true;
  try {
    payload.history = pacingRequest(
      payload.mode === "live_only" ? savedTask.value.history : payload.history
    );
    payload.live = pacingRequest(
      payload.mode === "history_only" ? savedTask.value.live : payload.live,
      true
    );
    if (payload.mode !== savedMode.value)
      await ElMessageBox.confirm(
        payload.mode === "live_only"
          ? "切换为仅实时会跳过尚未处理的旧帖子，开始后只同步新帖。确认切换？"
          : "切换搬运模式会重新加载运行策略。暂停中的任务继续保持暂停，确认切换？",
        "切换搬运模式",
        { type: "warning" }
      );
    if (payload.sync_deletions && !savedTask.value.sync_deletions)
      await ElMessageBox.confirm(
        "开启后，收到新实时帖的来源删除事件时，会尝试删除对应目标帖。删除后无法撤销。不会追删历史消息。确认开启？",
        "开启跟随源帖删除",
        { type: "warning" }
      );
    const result = await request(
      `management/tasks/${taskId}/settings`,
      payload
    );
    payload.revision = result.revision ?? payload.revision;
    savedMode.value = payload.mode;
    savedTask.value = JSON.parse(JSON.stringify(payload));
    Object.assign(data.value.task, {
      revision: payload.revision,
      history: payload.history,
      live: payload.live
    });
    if (result.reload_pending)
      ElMessage.warning(
        `任务 #${taskId} 配置已保存，但运行重载未完成，任务已暂停。请检查后手动恢复。`
      );
    else
      ElMessage.success(
        `任务 #${taskId} 的策略已保存，暂停中的任务仍需手动开始。`
      );
    if (result.bot_sync?.failed)
      ElMessage.warning("Bot 按钮暂未同步成功，可在 Bot 管理中重试");
    markSaved();
    await load();
  } catch (error) {
    if (
      error &&
      typeof error === "object" &&
      "code" in error &&
      error.code === "configuration_changed"
    )
      configurationConflict.value = true;
    if (error !== "cancel" && error !== "close") notifyError(error);
  } finally {
    saving.value = false;
  }
}
</script>
<template>
  <el-card shadow="never"
    ><template #header>搬运策略与发送节奏</template
    ><TaskPicker
      v-model="id"
      :tasks="tasks"
      :failed="failed"
      @retry="refreshTasks"
      :loading="loading"
      :dirty="dirty"
      :busy="saving"
      @refresh="load"
      @discard="discard"
    />
    <el-alert
      v-if="configurationConflict"
      type="warning"
      :closable="false"
      title="其他页面或 Bot 已修改配置。你的草稿仍保留；请先放弃修改并刷新最新配置，再重新应用需要的更改。"
      class="mb-4"
    />
    <el-form
      v-if="data"
      label-width="150px"
      label-position="top"
      :disabled="saving || loading"
      @submit.prevent="save"
    >
      <el-form-item label="搬运模式"
        ><el-select v-model="data.task.mode"
          ><el-option
            label="历史 + 实时（补齐后持续监听）"
            value="history_and_live" /><el-option
            label="仅历史（完成后停止）"
            value="history_only" /><el-option
            label="仅实时（从现在开始）"
            value="live_only" /></el-select
      ></el-form-item>
      <el-alert
        class="mb-4"
        type="info"
        :closable="false"
        :title="
          data.task.mode === 'history_and_live'
            ? '先按历史旧帖节奏补齐历史，再按实时新帖节奏持续监听；两个阶段独立设置。'
            : data.task.mode === 'history_only'
              ? '只搬运已确定范围内的历史帖子，完成后停止，不监听新帖。'
              : '只监听开始后的新帖，不补搬历史帖子。'
        "
      />
      <el-form-item label="跟随源帖删除">
        <el-switch v-model="data.task.sync_deletions" />
        <span class="ml-3">默认保留目标帖。开启后仅尽力跟随新实时帖；仅历史模式不生效。暂停、离线、尚未送达或无法确认对应关系时不追删。</span>
      </el-form-item>
      <div class="pacing-stages">
        <el-card
          v-if="data.task.mode !== 'live_only'"
          class="mb-4"
          shadow="never"
        >
          <template #header
            ><strong>历史旧帖</strong
            ><span class="ml-3 text-gray-400"
              >补搬已确定范围内的帖子</span
            ></template
          >
          <PacingFields :model-value="data.task.history" />
        </el-card>
        <el-card
          v-if="data.task.mode !== 'history_only'"
          class="mb-4"
          shadow="never"
        >
          <template #header
            ><strong>实时新帖</strong
            ><span class="ml-3 text-gray-400"
              >监听来源频道之后发布的帖子</span
            ></template
          >
          <PacingFields :model-value="data.task.live" live />
        </el-card>
      </div>
      <el-alert
        class="mb-5"
        type="info"
        :closable="false"
        title="间隔按批次计算，一组相册算一批，第一批不额外等待。去重和自定义表情保护始终开启；来源后续编辑不同步。"
      />
      <el-button
        type="primary"
        :loading="saving"
        :disabled="!dirty || loading"
        @click="save"
        >保存设置</el-button
      >
      <el-button
        :disabled="saving || loading"
        @click="
          router.push({ path: '/content/text', query: { task: String(id) } })
        "
        >配置文字规则</el-button
      >
      <el-button
        :disabled="saving || loading"
        @click="
          router.push({ path: '/tasks/index', query: { task: String(id) } })
        "
        >返回任务列表</el-button
      >
    </el-form></el-card
  >
</template>
<style scoped>
.pacing-stages {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
  align-items: start;
}
.pacing-stages > :only-child {
  grid-column: 1 / -1;
}
@media (max-width: 960px) {
  .pacing-stages {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
