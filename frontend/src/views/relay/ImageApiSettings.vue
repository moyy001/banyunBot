<script setup lang="ts">
import { onMounted, reactive, ref } from "vue";
import { ElMessage } from "element-plus";
import { request, notifyError } from "@/api/relay";
import { useDraftGuard } from "./useDraftGuard";
const emit = defineEmits<{ ready: [value: boolean]; busy: [value: boolean] }>();
const open = ref(false),
  loading = ref(false),
  configured = ref(false),
  enabled = ref(false);
const form = reactive({
  enabled: false,
  api_key: "",
  region: "beijing",
  workspace: "",
  edit_model: "qwen-image-2.0",
  timeout_seconds: 180,
  daily_limit: 100
});
const { markSaved } = useDraftGuard(
  () => (open.value ? form : undefined),
  () => loading.value
);
async function load() {
  loading.value = true;
  try {
    const result = await request("image-api/config");
    const config = result.config;
    Object.assign(form, config, { api_key: "" });
    configured.value = config.api_key_configured;
    enabled.value = config.enabled;
    emit("ready", configured.value && enabled.value);
    markSaved();
  } catch (error) {
    notifyError(error);
  } finally {
    loading.value = false;
  }
}
async function save() {
  if (loading.value) return;
  loading.value = true;
  emit("busy", true);
  try {
    const result = await request("image-api/config", { ...form });
    configured.value = result.config.api_key_configured;
    enabled.value = result.config.enabled;
    form.api_key = "";
    markSaved();
    open.value = false;
    emit("ready", configured.value && enabled.value);
    ElMessage.success("图片 API 配置已保存，下次处理直接生效");
  } catch (error) {
    notifyError(error);
  } finally {
    loading.value = false;
    emit("busy", false);
  }
}
async function show() {
  if (loading.value) return;
  await load();
  open.value = true;
  emit("busy", true);
}
function cancel() {
  if (loading.value) return;
  form.api_key = "";
  open.value = false;
  markSaved();
  emit("busy", false);
}
onMounted(load);
</script>

<template>
  <div class="flex flex-wrap items-center gap-3">
    <el-button :loading="loading" @click="show">图片 API 设置</el-button>
    <el-tag :type="enabled && configured ? 'success' : 'info'"
      >百炼图片 API：{{
        enabled && configured
          ? "已启用"
          : configured
            ? "已配置，未启用"
            : "未配置"
      }}</el-tag
    >
  </div>
  <el-dialog
    v-model="open"
    title="图片 API 设置"
    width="min(620px, 95vw)"
    top="4vh"
    body-class="relay-image-api-scroll"
    :close-on-click-modal="false"
    :close-on-press-escape="false"
    :show-close="false"
  >
    <el-alert
      type="info"
      :closable="false"
      class="mb-4"
      title="使用阿里云百炼识别图片文字并修改原图。预览与自动处理会把图片发送给百炼，并按服务商规则计费。"
    />
    <el-form label-position="top" :disabled="loading" @submit.prevent="save">
      <el-form-item label="百炼 API Key">
        <el-input
          v-model="form.api_key"
          type="password"
          autocomplete="new-password"
          :placeholder="
            configured
              ? '已配置，留空保留原 Key'
              : '填写与你选择地域对应的 API Key'
          "
        />
      </el-form-item>
      <el-row :gutter="16">
        <el-col :span="12"
          ><el-form-item label="服务地域"
            ><el-select v-model="form.region"
              ><el-option label="北京" value="beijing" /><el-option
                label="新加坡"
                value="singapore" /></el-select></el-form-item
        ></el-col>
        <el-col :span="12"
          ><el-form-item label="编辑模型"
            ><el-select v-model="form.edit_model"
              ><el-option
                label="标准：qwen-image-2.0"
                value="qwen-image-2.0" /><el-option
                label="Pro：qwen-image-2.0-pro"
                value="qwen-image-2.0-pro" /></el-select></el-form-item
        ></el-col>
      </el-row>
      <el-form-item label="工作空间 ID（选填）"
        ><el-input
          v-model="form.workspace"
          placeholder="留空使用百炼通用地址；填写时使用工作空间专属地址"
          maxlength="100"
      /></el-form-item>
      <el-row :gutter="16">
        <el-col :span="12"
          ><el-form-item label="每次请求超时（秒）"
            ><el-input-number
              v-model="form.timeout_seconds"
              :min="30"
              :max="300" /></el-form-item
        ></el-col>
        <el-col :span="12"
          ><el-form-item label="每日 API 调用上限"
            ><el-input-number
              v-model="form.daily_limit"
              :min="1"
              :max="10000" /></el-form-item
        ></el-col>
      </el-row>
      <p class="text-sm text-gray-500 mb-4">
        按北京时间每天重置。首次改图通常需要原图识别、图片编辑、结果识别三次调用；失败请求也占调用次数。缓存命中可减少重复调用。
      </p>
      <el-form-item label="启用自动处理"
        ><el-switch v-model="form.enabled" /><span class="ml-3 text-sm"
          >只执行任务中已开启的图片规则；不启用也可先预览。</span
        ></el-form-item
      >
    </el-form>
    <template #footer
      ><el-button :disabled="loading" @click="cancel">取消</el-button
      ><el-button type="primary" :loading="loading" @click="save"
        >保存配置</el-button
      ></template
    >
  </el-dialog>
</template>

<style>
.relay-image-api-scroll {
  max-height: calc(92vh - 132px);
  overflow-y: auto;
  overflow-x: hidden;
  overscroll-behavior: contain;
}
</style>
