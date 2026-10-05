<script setup lang="ts">
import { ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { request, notifyError } from "@/api/relay";
import { useTaskDetails } from "./useTaskDetails";
import TaskPicker from "./TaskPicker.vue";
const busy = ref(false);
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
} = useTaskDetails({
  editable: data => data.notifications,
  busy: () => busy.value
});
const flags = {
  notify_history_progress: "历史进度摘要",
  notify_history_complete: "历史完成",
  notify_live_discovered: "来源发现新帖",
  notify_live_delivered: "实时发布成功",
  notify_audit_anomaly: "核对异常",
  notify_audit_summary: "核对完成摘要",
  notify_failure: "搬运失败",
  notify_detection: "图片检测命中",
  notify_album_anomaly: "相册异常"
};
function preset(name: string) {
  for (const key of Object.keys(flags))
    data.value.notifications[key] =
      name === "all" ||
      ![
        "notify_history_progress",
        "notify_live_discovered",
        "notify_live_delivered"
      ].includes(key) ||
      (name === "standard" && key !== "notify_live_discovered");
}
async function save() {
  if (!id.value || !data.value || busy.value || loading.value || !dirty.value)
    return;
  const taskId = id.value;
  const payload = JSON.parse(JSON.stringify(data.value.notifications));
  if (
    payload.mode !== "private" &&
    !/^-?[1-9][0-9]*$/.test(String(payload.channel_id))
  )
    return ElMessage.warning("请填写有效的通知群或频道数字 ID。");
  busy.value = true;
  try {
    await request(`management/tasks/${taskId}/notifications`, payload);
    ElMessage.success("通知设置已保存");
    markSaved();
    await load();
  } catch (error) {
    notifyError(error);
  } finally {
    busy.value = false;
  }
}
async function test() {
  if (!id.value || busy.value || loading.value) return;
  if (dirty.value)
    return ElMessage.info("通知设置尚未保存，请先保存后再测试。");
  const taskId = id.value;
  busy.value = true;
  try {
    await ElMessageBox.confirm(
      "向该任务已保存的通知目标发送一条测试提醒？",
      "测试通知"
    );
    await request(`management/tasks/${taskId}/notification-test`, {});
    ElMessage.success("测试通知已发送");
  } catch (error) {
    if (error !== "cancel" && error !== "close") notifyError(error);
  } finally {
    busy.value = false;
  }
}
</script>
<template>
  <el-card shadow="never"
    ><template #header>任务通知设置</template
    ><TaskPicker
      v-model="id"
      :tasks="tasks"
      :failed="failed"
      @retry="refreshTasks"
      :loading="loading"
      :dirty="dirty"
      :busy="busy"
      @refresh="load"
      @discard="discard"
    />
    <el-form
      v-if="data?.notifications"
      label-position="top"
      :disabled="busy || loading"
      @submit.prevent="save"
      ><el-form-item label="通知预设"
        ><el-button @click="preset('essential')">精简</el-button
        ><el-button @click="preset('standard')">标准</el-button
        ><el-button @click="preset('all')">全部开启</el-button
        ><span class="ml-3 text-gray-400">选好后点击保存</span></el-form-item
      >
      <el-form-item label="投递方式"
        ><el-radio-group v-model="data.notifications.mode"
          ><el-radio value="private">Bot 私聊</el-radio
          ><el-radio value="channel">群 / 频道</el-radio
          ><el-radio value="both">私聊＋群 / 频道</el-radio></el-radio-group
        ></el-form-item
      >
      <el-form-item
        v-if="data.notifications.mode !== 'private'"
        label="通知群 / 频道数字 ID"
        ><el-input
          v-model="data.notifications.channel_id"
          placeholder="例如 -1001234567890" /></el-form-item
      ><el-form-item
        v-if="data.notifications.mode !== 'private'"
        label="论坛话题 ID（选填）"
        ><el-input-number
          v-model="data.notifications.message_thread_id"
          :min="1"
          :max="2147483647"
      /></el-form-item>
      <el-form-item
        v-if="
          data.notifications.notify_history_progress &&
          data.task.mode !== 'live_only'
        "
        label="历史进度通知频率"
        ><el-radio-group v-model="data.notifications.history_digest_every"
          ><el-radio :value="10">10 批</el-radio
          ><el-radio :value="20">20 批</el-radio
          ><el-radio :value="50">50 批</el-radio></el-radio-group
        ><span class="ml-3 text-gray-400"
          >按成功批次汇总，第一批也会提示</span
        ></el-form-item
      >
      <el-form-item label="提醒内容"
        ><div class="flex gap-x-6 gap-y-3 flex-wrap">
          <el-checkbox
            v-for="(label, key) in flags"
            :key="key"
            v-model="data.notifications[key]"
            >{{ label }}</el-checkbox
          >
        </div></el-form-item
      >
      <el-alert
        class="mb-5"
        type="info"
        :closable="false"
        title="Bot 必须能向通知目标发消息。也可在群内发送 /notify_here 任务ID 自动绑定群和话题。"
      />
      <el-button
        type="primary"
        :loading="busy"
        :disabled="!dirty || loading"
        @click="save"
        >保存设置</el-button
      ><el-button :disabled="busy || loading || dirty" @click="test"
        >测试已保存的通知目标</el-button
      >
    </el-form></el-card
  >
</template>
