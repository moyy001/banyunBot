<script setup lang="ts">
import { reactive, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { useRouter } from "vue-router";
import { request, notifyError } from "@/api/relay";
import { useTaskDetails } from "./useTaskDetails";
import TaskPicker from "./TaskPicker.vue";
import { useDraftGuard } from "./useDraftGuard";
const router = useRouter();
const dialog = ref(false),
  busy = ref(false);
const form = reactive<any>({});
const { markSaved, canLeave } = useDraftGuard(
  () => (dialog.value ? form : undefined),
  () => busy.value
);
const { tasks, id, data, loading, failed, refreshTasks, load } = useTaskDetails(
  {
    busy: () => busy.value,
    canLeave
  }
);
function cancel() {
  if (busy.value) return;
  dialog.value = false;
  markSaved();
}
function edit(rule?: any) {
  if (busy.value || loading.value || !id.value) return;
  if (dialog.value)
    return ElMessage.info("当前规则填写已保留，请继续填写或手动取消。");
  Object.keys(form).forEach(k => delete form[k]);
  Object.assign(
    form,
    rule || {
      kind: "plain",
      pattern: "",
      replacement: "",
      ignore_case: true,
      enabled: true
    }
  );
  dialog.value = true;
}
async function save(value = form) {
  if (!id.value || busy.value || loading.value) return;
  if (value.action !== "delete" && !value.pattern)
    return ElMessage.warning("请填写需要匹配的词句。");
  const taskId = id.value;
  busy.value = true;
  try {
    await request(`management/tasks/${taskId}/text-rules`, { ...value });
    ElMessage.success("规则已保存，Bot 和网页共用此规则");
    dialog.value = false;
    markSaved();
    await load();
  } catch (error) {
    notifyError(error);
  } finally {
    busy.value = false;
  }
}
async function remove(row: any) {
  if (busy.value || loading.value || dialog.value) return;
  busy.value = true;
  try {
    await ElMessageBox.confirm("确认删除这条替换规则？", "删除规则", {
      type: "warning"
    });
    busy.value = false;
    await save({ id: row.id, action: "delete" });
  } catch (error) {
    if (error !== "cancel" && error !== "close") notifyError(error);
  } finally {
    busy.value = false;
  }
}
</script>
<template>
  <el-card shadow="never"
    ><template #header>文字替换规则</template
    ><TaskPicker
      v-model="id"
      :tasks="tasks"
      :failed="failed"
      @retry="refreshTasks"
      :loading="loading"
      :busy="busy || dialog"
      @refresh="load" />
    <template v-if="data"
      ><div class="mb-4">
        <el-button type="primary" @click="edit()">添加规则</el-button
        ><el-button
          @click="
            router.push({ path: '/content/preview', query: { task: id } })
          "
          >测试替换</el-button
        >
      </div>
      <el-alert
        class="mb-4"
        type="info"
        :closable="false"
        title="规则按优先级依次执行，适用于正文和媒体说明。自定义表情本体不参与替换。"
      />
      <el-table :data="data.texts" stripe
        ><el-table-column
          prop="priority"
          label="优先级"
          width="85" /><el-table-column label="类型" width="85"
          ><template #default="{ row }">{{
            row.kind === "regex" ? "正则" : "普通"
          }}</template></el-table-column
        ><el-table-column
          prop="pattern"
          label="匹配内容"
          min-width="170" /><el-table-column
          prop="replacement"
          label="替换为"
          min-width="170" /><el-table-column label="启用" width="90"
          ><template #default="{ row }"
            ><el-switch
              :model-value="row.enabled"
              :disabled="busy"
              @change="
                save({ ...row, enabled: !row.enabled })
              " /></template></el-table-column
        ><el-table-column label="操作" width="130"
          ><template #default="{ row }"
            ><el-button link type="primary" @click="edit(row)">编辑</el-button
            ><el-button link type="danger" @click="remove(row)"
              >删除</el-button
            ></template
          ></el-table-column
        ><template #empty
          ><el-empty description="此任务暂无文字替换规则" /></template
      ></el-table> </template
  ></el-card>
  <el-dialog
    v-model="dialog"
    :title="form.id ? '编辑文字规则' : '添加文字规则'"
    width="min(580px, 95vw)"
    :close-on-click-modal="false"
    :close-on-press-escape="false"
    :show-close="false"
    ><el-form label-position="top" :disabled="busy" @submit.prevent="save()"
      ><el-form-item label="规则类型"
        ><el-radio-group v-model="form.kind"
          ><el-radio value="plain">普通替换</el-radio
          ><el-radio value="regex">正则替换</el-radio></el-radio-group
        ></el-form-item
      ><el-form-item label="匹配内容"
        ><el-input
          v-model="form.pattern"
          type="textarea"
          :rows="3"
          maxlength="500" /></el-form-item
      ><el-form-item label="替换为（留空表示删除匹配文字）"
        ><el-input
          v-model="form.replacement"
          type="textarea"
          :rows="3"
          maxlength="4000" /></el-form-item
      ><el-form-item
        ><el-checkbox v-model="form.ignore_case">忽略大小写</el-checkbox
        ><el-checkbox v-model="form.enabled"
          >启用规则</el-checkbox
        ></el-form-item
      ></el-form
    ><template #footer
      ><el-button :disabled="busy" @click="cancel">取消</el-button
      ><el-button type="primary" :loading="busy" @click="save()"
        >保存</el-button
      ></template
    ></el-dialog
  >
</template>
