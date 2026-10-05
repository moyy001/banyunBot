<script setup lang="ts">
import { computed, onMounted, ref, reactive } from "vue";
import { ElMessage } from "element-plus";
import { request, notifyError, dateText } from "@/api/relay";
import { useOverview } from "./useOverview";
import { useDraftGuard } from "./useDraftGuard";
defineOptions({ name: "RelayAuthorization" });
const users = ref<any[]>([]),
  loading = ref(true),
  busy = ref(false),
  dialog = ref(false);
const { data: overview } = useOverview();
const tasks = computed(() => overview.value?.tasks || []);
const form = reactive({
  user_id: "",
  label: "",
  enabled: true,
  expires_at: "",
  max_tasks: 5,
  daily_post_limit: 100
});
const selectedTask = ref<number>(),
  selectedUser = ref<string>();
const { markSaved } = useDraftGuard(
  () => (dialog.value ? form : undefined),
  () => busy.value
);
function cancel() {
  if (busy.value) return;
  dialog.value = false;
  markSaved();
}
async function load() {
  loading.value = true;
  try {
    const result = await request("authorization/users");
    users.value = result.users;
  } catch (error) {
    notifyError(error);
  } finally {
    loading.value = false;
  }
}
function edit(user?: any) {
  if (dialog.value)
    return ElMessage.info(
      "当前授权填写已保留，请完成或手动取消后再打开其他用户。"
    );
  Object.assign(
    form,
    user
      ? {
          user_id: String(user.user_id),
          label: user.label || "",
          enabled: user.enabled,
          expires_at: user.expires_at || "",
          max_tasks: user.max_tasks,
          daily_post_limit: user.daily_post_limit
        }
      : {
          user_id: "",
          label: "",
          enabled: true,
          expires_at: "",
          max_tasks: 5,
          daily_post_limit: 100
        }
  );
  dialog.value = true;
}
async function save() {
  if (busy.value) return;
  if (!/^[1-9][0-9]*$/.test(form.user_id))
    return ElMessage.warning("请输入 Telegram 数字用户 ID");
  busy.value = true;
  try {
    await request("authorization/users", {
      ...form,
      user_id: form.user_id,
      expires_at: form.expires_at
        ? new Date(form.expires_at).toISOString()
        : null
    });
    dialog.value = false;
    markSaved();
    ElMessage.success("授权已保存");
    await load();
  } catch (error) {
    notifyError(error);
  } finally {
    busy.value = false;
  }
}
async function assign() {
  if (!selectedTask.value || !selectedUser.value || busy.value) return;
  busy.value = true;
  try {
    await request(`tasks/${selectedTask.value}/owner`, {
      user_id: selectedUser.value
    });
    ElMessage.success("任务归属已更新，授权用户现在可以通过 Bot 管理此任务");
    await load();
  } catch (error) {
    notifyError(error);
  } finally {
    busy.value = false;
  }
}
function expired(user: any) {
  return user.expires_at && new Date(user.expires_at).getTime() <= Date.now();
}
onMounted(load);
</script>
<template>
  <el-card shadow="never">
    <template #header
      ><div class="flex flex-wrap items-center justify-between gap-3">
        <span class="font-semibold">商用授权管理</span>
        <div>
          <el-button type="primary" @click="edit()">新增授权用户</el-button
          ><el-button :loading="loading" @click="load">刷新</el-button>
        </div>
      </div></template
    >
    <el-alert
      class="mb-5"
      :closable="false"
      type="info"
      title="授权用户通过 Bot 管理自己的任务。相册算一帖，每个接收频道成功发布算一次；过滤和失败不计成功额度。日期按北京时间统计。"
    />
    <el-table :data="users" v-loading="loading" stripe>
      <el-table-column label="用户" min-width="180"
        ><template #default="{ row }"
          ><div>{{ row.label || "未命名用户" }}</div>
          <div class="text-sm text-gray-400">{{ row.user_id }}</div></template
        ></el-table-column
      >
      <el-table-column label="授权状态" width="120"
        ><template #default="{ row }"
          ><el-tag :type="!row.enabled || expired(row) ? 'info' : 'success'">{{
            !row.enabled ? "已停用" : expired(row) ? "已到期" : "有效"
          }}</el-tag></template
        ></el-table-column
      >
      <el-table-column label="到期时间" min-width="180"
        ><template #default="{ row }">{{
          row.expires_at ? dateText(row.expires_at) : "长期有效"
        }}</template></el-table-column
      >
      <el-table-column label="任务数 / 上限" width="150"
        ><template #default="{ row }"
          >{{ row.task_count ?? 0 }} / {{ row.max_tasks || "不限" }}</template
        ></el-table-column
      >
      <el-table-column label="今日成功 / 上限" width="170"
        ><template #default="{ row }"
          >{{ row.used_today ?? 0 }} /
          {{ row.daily_post_limit || "不限" }}</template
        ></el-table-column
      >
      <el-table-column label="操作" width="85" fixed="right"
        ><template #default="{ row }"
          ><el-button link type="primary" @click="edit(row)"
            >修改</el-button
          ></template
        ></el-table-column
      >
      <template #empty
        ><el-empty
          description="暂无授权用户，可添加用户 ID 并设置额度"
          :image-size="80"
      /></template>
    </el-table>
    <el-divider />
    <h3 class="font-semibold mb-3">分配已有任务</h3>
    <p class="text-sm text-gray-500 mb-3">
      选择一条独立绑定及其授权用户。新建任务也会自动记录创建者，其他用户不能访问这条任务。
    </p>
    <div class="flex flex-wrap gap-3">
      <el-select
        v-model="selectedTask"
        filterable
        placeholder="选择任务"
        style="width: min(430px, 100%)"
        ><el-option
          v-for="task in tasks"
          :key="task.id"
          :value="task.id"
          :label="`#${task.id} ${task.source} → ${task.target}`" /></el-select
      ><el-select
        v-model="selectedUser"
        filterable
        placeholder="选择授权用户"
        style="width: 260px"
        ><el-option
          v-for="user in users"
          :key="user.user_id"
          :value="String(user.user_id)"
          :label="`${user.label || '用户'} · ${user.user_id}`" /></el-select
      ><el-button
        type="primary"
        :disabled="!selectedTask || !selectedUser"
        :loading="busy"
        @click="assign"
        >保存归属</el-button
      >
    </div>
  </el-card>
  <el-dialog
    v-model="dialog"
    title="设置用户授权"
    width="min(560px,95vw)"
    :close-on-click-modal="false"
    :close-on-press-escape="false"
    :show-close="false"
  >
    <el-form label-position="top" :disabled="busy" @submit.prevent="save"
      ><el-form-item label="Telegram 数字用户 ID"
        ><el-input
          v-model="form.user_id"
          placeholder="填写用户的数字 ID" /></el-form-item
      ><el-form-item label="备注名称"
        ><el-input
          v-model="form.label"
          maxlength="80"
          placeholder="便于识别的名称" /></el-form-item
      ><el-form-item label="授权开关"
        ><el-switch
          v-model="form.enabled"
          active-text="允许使用" /></el-form-item
      ><el-form-item label="有效期（留空长期有效）"
        ><el-date-picker
          v-model="form.expires_at"
          type="datetime"
          value-format="YYYY-MM-DDTHH:mm:ss"
          placeholder="选择到期时间"
          style="width: 100%" /></el-form-item
      ><el-row :gutter="16"
        ><el-col :span="12"
          ><el-form-item label="任务数量上限"
            ><el-input-number
              v-model="form.max_tasks"
              :min="0"
              :max="100000" /></el-form-item></el-col
        ><el-col :span="12"
          ><el-form-item label="每日成功帖子上限"
            ><el-input-number
              v-model="form.daily_post_limit"
              :min="0"
              :max="1000000" /></el-form-item></el-col
      ></el-row>
      <p class="text-sm text-gray-500">
        额度为 0 表示不限制。停用或到期会阻止继续发送，绑定与记录保留。
      </p></el-form
    >
    <template #footer
      ><el-button :disabled="busy" @click="cancel">取消</el-button
      ><el-button type="primary" :loading="busy" @click="save"
        >保存授权</el-button
      ></template
    >
  </el-dialog>
</template>
