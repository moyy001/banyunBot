<script setup lang="ts">
import { reactive, ref } from "vue";
import { ElMessage } from "element-plus";
import { request, notifyError } from "@/api/relay";
import { useRouter } from "vue-router";
import { useDraftGuard } from "./useDraftGuard";
import PacingFields from "./PacingFields.vue";
import { pacingRequest } from "./pacingForm";
const emit = defineEmits(["created"]);
const router = useRouter();
const ready = ref(false);
const dialog = ref(false),
  busy = ref(false),
  targets = ref<any[]>([]);
const pacing = (live = false) => ({
  mode: live ? "immediate" : "source_interval",
  speed_factor: 1,
  min_delay_seconds: 0,
  max_delay_seconds: 0,
  fixed_delay_seconds: 5
});
const form = reactive({
  source_link: "",
  end_link: "",
  target_id: "",
  mode: "history_and_live",
  history: pacing(),
  live: pacing(true)
});
const { markSaved } = useDraftGuard(
  () => (dialog.value ? form : undefined),
  () => dialog.value && busy.value
);
function cancel() {
  form.source_link = form.end_link = form.target_id = "";
  form.mode = "history_and_live";
  Object.assign(form.history, pacing());
  Object.assign(form.live, pacing(true));
  dialog.value = false;
  markSaved();
}
async function open() {
  if (dialog.value)
    return ElMessage.info("任务填写已保留，请继续填写或手动取消。");
  dialog.value = true;
  ready.value = false;
  busy.value = true;
  try {
    const result = await request("management/targets");
    targets.value = result.targets;
    ready.value = result.ready;
  } catch (error) {
    notifyError(error);
  } finally {
    busy.value = false;
  }
}
async function create() {
  if (busy.value || !ready.value) return;
  if (!form.source_link || !form.target_id)
    return ElMessage.warning("请填写来源帖子链接和目标频道");
  try {
    busy.value = true;
    const result = await request("management/tasks", {
      ...form,
      history: pacingRequest(
        form.mode === "live_only" ? pacing() : form.history
      ),
      live: pacingRequest(
        form.mode === "history_only" ? pacing(true) : form.live,
        true
      ),
      end_link: form.mode === "live_only" ? "" : form.end_link,
      start_paused: true
    });
    if (!Number.isSafeInteger(result.task_id) || result.task_id <= 0)
      throw new Error(
        "服务未返回有效任务编号，创建结果未确认，请刷新任务列表核对"
      );
    ElMessage.success(
      `任务 #${result.task_id} 已创建并暂停，请检查设置后手动开始。`
    );
    cancel();
    emit("created");
    await router.push({
      path: "/tasks/settings",
      query: { task: String(result.task_id) }
    });
  } catch (error) {
    if (error !== "cancel" && error !== "close") notifyError(error);
  } finally {
    busy.value = false;
  }
}
</script>
<template>
  <el-button type="primary" @click="open">创建任务</el-button>
  <el-dialog
    v-model="dialog"
    title="创建搬运任务"
    width="min(680px, 95vw)"
    :close-on-click-modal="false"
    :close-on-press-escape="false"
    :show-close="false"
  >
    <el-alert
      v-if="!ready && !busy"
      type="warning"
      :closable="false"
      class="mb-4"
    >
      <template #title>请先登录搬运账号，再创建任务</template>
      <el-button
        link
        type="primary"
        @click="
          dialog = false;
          router.push('/accounts/index');
        "
        >前往账号管理</el-button
      >
    </el-alert>
    <el-form
      label-position="top"
      :disabled="busy || !ready"
      @submit.prevent="create"
    >
      <el-form-item label="来源起点帖子链接（必填）"
        ><el-input
          v-model="form.source_link"
          placeholder="https://t.me/频道/消息ID"
      /></el-form-item>
      <el-form-item
        v-if="form.mode !== 'live_only'"
        label="历史终点帖子链接（选填）"
        ><el-input
          v-model="form.end_link"
          placeholder="留空自动冻结为来源当前最新帖子"
      /></el-form-item>
      <el-form-item label="目标频道"
        ><el-select
          v-model="form.target_id"
          filterable
          allow-create
          default-first-option
          placeholder="选择有权限的频道，或输入数字频道 ID"
          ><el-option
            v-for="item in targets"
            :key="item.id"
            :value="item.id"
            :label="`${item.title} (${item.id})`" /></el-select
      ></el-form-item>
      <el-form-item label="搬运模式"
        ><el-select v-model="form.mode"
          ><el-option label="历史 + 实时" value="history_and_live" /><el-option
            label="仅历史"
            value="history_only" /><el-option
            label="仅实时"
            value="live_only" /></el-select
      ></el-form-item>
      <el-collapse
        ><el-collapse-item
          v-if="form.mode !== 'live_only'"
          title="历史旧帖发送节奏"
          name="history"
          ><PacingFields :model-value="form.history" /></el-collapse-item
        ><el-collapse-item
          v-if="form.mode !== 'history_only'"
          title="实时新帖发送节奏"
          name="live"
          ><PacingFields :model-value="form.live" live /></el-collapse-item
      ></el-collapse>
      <el-alert
        class="mt-4"
        type="info"
        :closable="false"
        title="自动检查频道权限、循环映射和相册边界。创建后保持暂停，配置规则后在任务列表手动开始。"
      /> </el-form
    ><template #footer
      ><el-button :disabled="busy" @click="cancel">取消</el-button
      ><el-button
        type="primary"
        :loading="busy"
        :disabled="!ready"
        @click="create"
        >创建并继续配置</el-button
      ></template
    >
  </el-dialog>
</template>
