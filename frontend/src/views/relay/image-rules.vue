<script setup lang="ts">
import { reactive, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { request, notifyError } from "@/api/relay";
import { useTaskDetails } from "./useTaskDetails";
import TaskPicker from "./TaskPicker.vue";
import { useDraftGuard } from "./useDraftGuard";
const dialog = ref(false),
  busy = ref(false);
const form = reactive({ detector: "qr", pattern: "", template: "" });
const fileReading = ref(false),
  fileKey = ref(0);
let fileGeneration = 0;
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
  fileGeneration++;
  fileReading.value = false;
  dialog.value = false;
  form.template = "";
  markSaved();
}
function add() {
  if (busy.value || loading.value || !id.value) return;
  if (dialog.value)
    return ElMessage.info("检测规则填写已保留，请继续填写或手动取消。");
  Object.assign(form, { detector: "qr", pattern: "", template: "" });
  fileKey.value++;
  dialog.value = true;
}
async function file(event: Event) {
  const value = (event.target as HTMLInputElement).files?.[0];
  if (!value) return;
  if (value.size > 2 * 1024 * 1024)
    return ElMessage.warning("图片不能超过 2 MB");
  if (!["image/png", "image/jpeg"].includes(value.type))
    return ElMessage.warning("请使用 PNG 或 JPEG 图片。");
  const version = ++fileGeneration;
  fileReading.value = true;
  const reader = new FileReader();
  reader.onload = () => {
    if (version !== fileGeneration || !dialog.value) return;
    fileReading.value = false;
    form.template = String(reader.result).split(",")[1];
    if (!form.pattern) form.pattern = value.name;
  };
  reader.onerror = () => {
    if (version === fileGeneration) {
      fileReading.value = false;
      ElMessage.error("模板读取失败，请重新选择图片。");
    }
  };
  reader.readAsDataURL(value);
}
async function save(value: any = form) {
  if (!id.value || busy.value || loading.value || fileReading.value) return;
  if (!value.id && value.action !== "delete") {
    if (!value.pattern?.trim())
      return ElMessage.warning("请填写匹配内容或模板名称。");
    if (value.detector === "logo" && !value.template)
      return ElMessage.warning("请先选择 Logo 模板图片。");
  }
  const taskId = id.value;
  busy.value = true;
  try {
    await request(`management/tasks/${taskId}/image-rules`, { ...value });
    ElMessage.success("图片检测规则已保存");
    dialog.value = false;
    form.template = "";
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
    await ElMessageBox.confirm("确认删除这条图片检测规则？", "删除检测规则", {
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
    ><template #header>图片检测规则</template
    ><TaskPicker
      v-model="id"
      :tasks="tasks"
      :failed="failed"
      @retry="refreshTasks"
      :loading="loading"
      :busy="busy || dialog"
      @refresh="load" />
    <template v-if="data"
      ><el-alert
        class="mb-4"
        type="info"
        :closable="false"
        title="命中检测只发送提醒，图片仍照常搬运。检测器需要在系统配置中启用。"
      />
      <div class="mb-4 flex gap-3 items-center flex-wrap">
        <el-button type="primary" @click="add">添加规则</el-button
        ><el-tag
          v-for="(enabled, name) in data.detectors"
          :key="name"
          :type="enabled ? 'success' : 'info'"
          >{{ String(name).toUpperCase() }}
          {{ enabled ? "已启用" : "未启用" }}</el-tag
        >
      </div>
      <el-table :data="data.images" stripe
        ><el-table-column prop="id" label="ID" width="80" /><el-table-column
          label="检测器"
          width="110"
          ><template #default="{ row }">{{
            row.detector.toUpperCase()
          }}</template></el-table-column
        ><el-table-column
          prop="pattern"
          label="匹配词 / 模板名称"
          min-width="230" /><el-table-column label="启用" width="90"
          ><template #default="{ row }"
            ><el-switch
              :model-value="row.enabled"
              :disabled="busy"
              @change="
                save({ id: row.id, enabled: !row.enabled })
              " /></template></el-table-column
        ><el-table-column label="操作" width="90"
          ><template #default="{ row }"
            ><el-button link type="danger" @click="remove(row)"
              >删除</el-button
            ></template
          ></el-table-column
        ><template #empty
          ><el-empty description="此任务暂无图片检测规则" /></template
      ></el-table> </template></el-card
  ><el-dialog
    v-model="dialog"
    title="添加图片检测规则"
    width="min(550px, 95vw)"
    :close-on-click-modal="false"
    :close-on-press-escape="false"
    :show-close="false"
    ><el-form label-position="top" :disabled="busy" @submit.prevent="save()"
      ><el-form-item label="检测器"
        ><el-select v-model="form.detector"
          ><el-option label="二维码内容" value="qr" /><el-option
            label="OCR 文字"
            value="ocr" /><el-option
            label="Logo 图案"
            value="logo" /></el-select></el-form-item
      ><el-form-item :label="form.detector === 'logo' ? '模板名称' : '匹配内容'"
        ><el-input
          v-model="form.pattern"
          :placeholder="
            form.detector === 'qr'
              ? '输入匹配词，* 表示任意二维码'
              : '请输入匹配文字或模板名称'
          "
          maxlength="2000" /></el-form-item
      ><el-form-item
        v-if="form.detector === 'logo'"
        label="Logo 模板（PNG / JPEG，最大 2 MB）"
        ><input
          :key="fileKey"
          :disabled="busy"
          type="file"
          accept="image/png,image/jpeg"
          @change="file" /></el-form-item></el-form
    ><template #footer
      ><el-button :disabled="busy" @click="cancel">取消</el-button
      ><el-button type="primary" :loading="busy || fileReading" @click="save()"
        >保存</el-button
      ></template
    ></el-dialog
  >
</template>
