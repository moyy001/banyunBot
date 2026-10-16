<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ElMessage, type UploadFile } from "element-plus";
import { request, notifyError } from "@/api/relay";
const props = defineProps<{
  taskId?: number;
  pattern: string;
  action: string;
  replacement: string;
}>();
const emit = defineEmits<{ busy: [value: boolean] }>();
const reading = ref(false),
  busy = ref(false),
  original = ref(""),
  result = ref<any>();
let generation = 0;
const image = computed(() =>
  result.value?.image
    ? `data:${result.value.mime_type};base64,${result.value.image}`
    : ""
);
watch(
  () => [props.taskId, props.pattern, props.action, props.replacement],
  () => {
    generation++;
    result.value = undefined;
  }
);
async function choose(file: UploadFile) {
  if (busy.value || reading.value || !file.raw) return;
  if (!["image/jpeg", "image/png", "image/webp"].includes(file.raw.type))
    return ElMessage.warning("请使用 JPEG、PNG 或静态 WebP 图片");
  if (file.raw.size > 10 * 1024 * 1024)
    return ElMessage.warning("预览图片最大 10 MB");
  const version = ++generation;
  reading.value = true;
  result.value = undefined;
  try {
    const value = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.onerror = () => reject(new Error("图片读取失败"));
      reader.readAsDataURL(file.raw!);
    });
    if (version === generation) original.value = value;
  } catch (error) {
    notifyError(error);
  } finally {
    reading.value = false;
  }
}
async function preview() {
  if (busy.value || reading.value || !props.taskId) return;
  if (!original.value) return ElMessage.warning("请先选择测试图片");
  if (
    !props.pattern.trim() ||
    (props.action === "replace_text" && !props.replacement.trim())
  )
    return ElMessage.warning("请先填写匹配文字和替换文字");
  const version = generation;
  busy.value = true;
  emit("busy", true);
  try {
    const value = await request(`tasks/${props.taskId}/image-preview`, {
      image: original.value.split(",")[1],
      rule: {
        pattern: props.pattern,
        action: props.action,
        replacement: props.replacement
      }
    });
    if (version === generation) {
      result.value = value;
      if (value.warning) ElMessage.warning(value.warning);
      else
        ElMessage.success(
          value.edited
            ? "预览完成，文字校验通过，请核对画面"
            : "没有匹配到指定文字，图片保持原样"
        );
    }
  } catch (error) {
    notifyError(error);
  } finally {
    busy.value = false;
    emit("busy", false);
  }
}
</script>

<template>
  <div class="border rounded p-4 w-full">
    <p class="font-medium mb-2">先预览图片效果</p>
    <p class="text-sm text-gray-500 mb-3">
      预览调用
      API，但不保存规则、不向频道发帖。自动识别结果不能代替检查画面，请核对人物、背景和其他文字是否保留。
    </p>
    <div class="flex gap-3 mb-3">
      <el-upload
        :auto-upload="false"
        :show-file-list="false"
        :on-change="choose"
        :disabled="busy || reading"
        accept="image/jpeg,image/png,image/webp"
        ><el-button :loading="reading">选择测试图片</el-button></el-upload
      ><el-button
        type="primary"
        :loading="busy"
        :disabled="!original || reading"
        @click="preview"
        >识别并预览修改</el-button
      >
    </div>
    <el-progress
      v-if="busy"
      :percentage="100"
      status=""
      :indeterminate="true"
      :show-text="false"
      class="mb-3"
    />
    <div v-if="original" class="grid grid-cols-1 md:grid-cols-2 gap-4">
      <div>
        <p class="mb-2">原图</p>
        <el-image
          :src="original"
          fit="contain"
          class="w-full"
          style="max-height: 360px"
          :preview-src-list="[original]"
        />
      </div>
      <div v-if="image">
        <p class="mb-2">{{ result.edited ? "修改后" : "未命中，保持原图" }}</p>
        <el-image
          :src="image"
          fit="contain"
          class="w-full"
          style="max-height: 360px"
          :preview-src-list="[image]"
        />
      </div>
    </div>
    <template v-if="result"
      ><el-alert
        v-if="result.warning"
        :title="result.warning"
        type="warning"
        :closable="false"
        class="mt-3"
      />
      <p class="font-medium mt-3 mb-2">原图识别文字</p>
      <pre class="whitespace-pre-wrap text-sm">{{
        result.ocr_text || "未识别到文字"
      }}</pre>
      <template v-if="result.edited"
        ><p class="font-medium mt-3 mb-2">修改后识别文字</p>
        <pre class="whitespace-pre-wrap text-sm">{{
          result.result_text || "未识别到文字"
        }}</pre>
      </template></template
    >
  </div>
</template>
