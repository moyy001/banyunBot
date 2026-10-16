<script setup lang="ts">
import { reactive, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { request, notifyError } from "@/api/relay";
import { useTaskDetails } from "./useTaskDetails";
import TaskPicker from "./TaskPicker.vue";
import { useDraftGuard } from "./useDraftGuard";
import ImageApiSettings from "./ImageApiSettings.vue";
import ImageRulePreview from "./ImageRulePreview.vue";
const apiReady = ref(false),
  apiBusy = ref(false),
  previewBusy = ref(false);
const dialog = ref(false),
  busy = ref(false);
const form = reactive({
  id: undefined as number | undefined,
  detector: "qr",
  pattern: "",
  template: "",
  image_action: "notify",
  replacement: "",
  enabled: true
});
const actionLabels: Record<string, string> = {
  notify: "检测提醒",
  replace_text: "替换图中文字",
  erase_text: "清除文字水印"
};
watch(
  () => form.detector,
  value => {
    if (value !== "ocr") form.image_action = "notify";
  }
);
watch(
  () => form.image_action,
  value => {
    if (!form.id) form.enabled = value === "notify";
  }
);
watch(
  () => [form.pattern, form.replacement, form.image_action],
  () => {
    if (dialog.value && form.id && form.image_action !== "notify")
      form.enabled = false;
  }
);
const fileReading = ref(false),
  fileKey = ref(0);
let fileGeneration = 0;
const { markSaved, canLeave } = useDraftGuard(
  () => (dialog.value ? form : undefined),
  () => busy.value || apiBusy.value || previewBusy.value
);
const { tasks, id, data, loading, failed, refreshTasks, load } = useTaskDetails(
  {
    busy: () => busy.value || apiBusy.value || previewBusy.value,
    canLeave
  }
);
function cancel() {
  if (busy.value || previewBusy.value) return;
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
  Object.assign(form, {
    id: undefined,
    detector: "qr",
    pattern: "",
    template: "",
    image_action: "notify",
    replacement: "",
    enabled: true
  });
  fileKey.value++;
  dialog.value = true;
}
function edit(row: any) {
  if (busy.value || dialog.value || apiBusy.value) return;
  Object.assign(form, {
    id: row.id,
    detector: row.detector,
    pattern: row.pattern,
    template: "",
    image_action: row.image_action || "notify",
    replacement: row.replacement || "",
    enabled: row.enabled
  });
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
  if (
    !id.value ||
    busy.value ||
    loading.value ||
    fileReading.value ||
    previewBusy.value ||
    apiBusy.value
  )
    return;
  if (!value.id && value.action !== "delete") {
    if (!value.pattern?.trim())
      return ElMessage.warning("请填写匹配内容或模板名称。");
    if (value.detector === "logo" && !value.template)
      return ElMessage.warning("请先选择 Logo 模板图片。");
  }
  if (value.image_action && value.image_action !== "notify") {
    if (value.pattern?.length > 300)
      return ElMessage.warning("图片编辑匹配文字最多 300 字");
    if (value.image_action === "replace_text" && !value.replacement?.trim())
      return ElMessage.warning("请填写替换后的文字");
    if (value.enabled && !apiReady.value)
      return ElMessage.warning("请先配置并启用图片 API，或先保存为停用规则");
  }
  const taskId = id.value;
  busy.value = true;
  try {
    await request(`management/tasks/${taskId}/image-rules`, { ...value });
    ElMessage.success("图片规则已保存");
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
    ><template #header>图片检测与替换</template
    ><TaskPicker
      v-model="id"
      :tasks="tasks"
      :failed="failed"
      @retry="refreshTasks"
      :loading="loading"
      :busy="busy || dialog || apiBusy || previewBusy"
      @refresh="load" />
    <template v-if="data"
      ><el-alert
        class="mb-4"
        type="info"
        :closable="false"
        title="检测提醒保留原图；OCR 编辑规则会替换图中文字或清除文字水印。新增编辑规则默认停用，请先预览，再开启。API 失败或结果校验失败时暂停本批次，不发送原图。"
      />
      <div class="mb-4 flex gap-3 items-center flex-wrap">
        <el-button type="primary" @click="add">添加规则</el-button
        ><ImageApiSettings
          @ready="apiReady = $event"
          @busy="apiBusy = $event"
        />
        <el-tag
          v-for="(enabled, name) in data.detectors"
          :key="name"
          :type="
            enabled || (String(name) === 'ocr' && apiReady) ? 'success' : 'info'
          "
          >{{ String(name).toUpperCase() }}
          {{
            enabled || (String(name) === "ocr" && apiReady)
              ? "已启用"
              : "未启用"
          }}</el-tag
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
          min-width="230" /><el-table-column label="命中后处理" min-width="160"
          ><template #default="{ row }"
            >{{ actionLabels[row.image_action || "notify"] }}
            <div
              v-if="row.image_action === 'replace_text'"
              class="text-sm text-gray-500"
            >
              → {{ row.replacement }}
            </div></template
          ></el-table-column
        ><el-table-column label="启用" width="90"
          ><template #default="{ row }"
            ><el-switch
              :model-value="row.enabled"
              :disabled="busy"
              @change="
                save({
                  id: row.id,
                  enabled: !row.enabled,
                  image_action: row.image_action || 'notify',
                  replacement: row.replacement
                })
              " /></template></el-table-column
        ><el-table-column label="操作" width="145"
          ><template #default="{ row }"
            ><el-button
              v-if="row.detector === 'ocr'"
              link
              type="primary"
              @click="edit(row)"
              >修改 / 预览</el-button
            ><el-button link type="danger" @click="remove(row)"
              >删除</el-button
            ></template
          ></el-table-column
        ><template #empty
          ><el-empty description="此任务暂无图片检测规则" /></template
      ></el-table> </template></el-card
  ><el-dialog
    v-model="dialog"
    :title="form.id ? '修改图片规则' : '添加图片规则'"
    width="min(850px, 95vw)"
    top="4vh"
    body-class="relay-image-rule-scroll"
    :close-on-click-modal="false"
    :close-on-press-escape="false"
    :show-close="false"
    ><el-form
      label-position="top"
      :disabled="busy || previewBusy"
      @submit.prevent="save()"
      ><el-form-item label="检测器"
        ><el-select v-model="form.detector" :disabled="Boolean(form.id)"
          ><el-option label="二维码内容" value="qr" /><el-option
            label="OCR 文字"
            value="ocr" /><el-option
            label="Logo 图案"
            value="logo" /></el-select></el-form-item
      ><el-form-item v-if="form.detector === 'ocr'" label="识别命中后"
        ><el-select v-model="form.image_action"
          ><el-option
            label="仅发送检测提醒，图片保持原样"
            value="notify" /><el-option
            label="替换图中的文字 / 文字水印"
            value="replace_text" /><el-option
            label="清除文字 / 文字水印并修复背景"
            value="erase_text" /></el-select></el-form-item
      ><el-form-item :label="form.detector === 'logo' ? '模板名称' : '匹配内容'"
        ><el-input
          v-model="form.pattern"
          :placeholder="
            form.detector === 'qr'
              ? '输入匹配词，* 表示任意二维码'
              : '请输入匹配文字或模板名称'
          "
          :maxlength="
            form.image_action === 'notify' ? 2000 : 300
          " /></el-form-item
      ><el-form-item
        v-if="form.image_action === 'replace_text'"
        label="替换后的文字"
        ><el-input
          v-model="form.replacement"
          maxlength="300"
          placeholder="例如：我的频道 @mychannel" /></el-form-item
      ><el-form-item label="启用规则"
        ><el-switch v-model="form.enabled" /><span
          v-if="form.image_action !== 'notify'"
          class="ml-3 text-sm text-gray-500"
          >默认停用，先检查预览效果。只影响当前任务。</span
        ></el-form-item
      ><el-form-item
        v-if="form.detector === 'logo'"
        label="Logo 模板（PNG / JPEG，最大 2 MB）"
        ><input
          :key="fileKey"
          :disabled="busy"
          type="file"
          accept="image/png,image/jpeg"
          @change="file" /></el-form-item></el-form
    ><ImageRulePreview
      v-if="form.detector === 'ocr' && form.image_action !== 'notify'"
      :task-id="id"
      :pattern="form.pattern"
      :action="form.image_action"
      :replacement="form.replacement"
      @busy="previewBusy = $event"
    />
    <template #footer
      ><el-button :disabled="busy || previewBusy" @click="cancel"
        >取消</el-button
      ><el-button
        type="primary"
        :loading="busy || fileReading"
        :disabled="previewBusy"
        @click="save()"
        >保存</el-button
      ></template
    ></el-dialog
  >
</template>

<style>
.relay-image-rule-scroll {
  max-height: calc(92vh - 132px);
  overflow-y: auto;
  overflow-x: hidden;
  overscroll-behavior: contain;
}
</style>
