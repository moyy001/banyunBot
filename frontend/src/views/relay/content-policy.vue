<script setup lang="ts">
import { computed, onUnmounted, reactive, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import { request, notifyError } from "@/api/relay";
import { useTaskSelection } from "./useTaskSelection";
import { useDraftGuard } from "./useDraftGuard";
import TaskPicker from "./TaskPicker.vue";

defineOptions({ name: "RelayContentPolicy" });
const route = useRoute();
const fetching = ref(false),
  loaded = ref(false),
  busy = ref(false),
  confirming = ref(false);
const interacting = computed(() => busy.value || confirming.value);
const scene = computed(() =>
  route.path.endsWith("lines")
    ? "lines"
    : route.path.endsWith("suffix")
      ? "suffix"
      : route.path.endsWith("links")
        ? "links"
        : route.path.endsWith("mentions")
          ? "mentions"
          : "filter"
);
const titles = {
  filter: "屏蔽词与触发词",
  lines: "删行替换",
  suffix: "后缀文案",
  links: "屏蔽链接",
  mentions: "删除 @用户"
};
const form = reactive({
  filter_mode: "off",
  blocked_words: [] as string[],
  trigger_words: [] as string[],
  ignore_case: true,
  block_links: false,
  remove_mentions: false,
  line_rules: [] as any[],
  suffix_text: "",
  suffix_entities: [] as any[],
  suffix_enabled: false
});
const words = ref("");
const { dirty, markSaved, restoreSaved, canLeave } = useDraftGuard(
  () => ({ form, words: words.value }),
  () => interacting.value
);
const {
  tasks,
  id,
  failed,
  refreshTasks,
  loading: overviewLoading
} = useTaskSelection({ canLeave });
const loading = computed(
  () => fetching.value || (overviewLoading.value && !tasks.value.length)
);
const sample = ref("");
const preview = ref<any>();
const suffixInput = ref<any>();
const htmlSuffix = computed(() => /<\/?[A-Za-z][^>]*>/.test(form.suffix_text));
function settingsPayload(currentSection = false) {
  const fields = {
    filter: ["filter_mode", "blocked_words", "trigger_words", "ignore_case"],
    lines: ["line_rules"],
    links: ["block_links"],
    mentions: ["remove_mentions"],
    suffix: ["suffix_text", "suffix_entities", "suffix_enabled"]
  };
  const payload: any = JSON.parse(
    JSON.stringify(
      currentSection
        ? Object.fromEntries(
            fields[scene.value].map(key => [key, (form as any)[key]])
          )
        : form
    )
  );
  if (htmlSuffix.value && "suffix_text" in payload) {
    payload.suffix_html = form.suffix_text;
    delete payload.suffix_text;
    delete payload.suffix_entities;
  }
  return payload;
}
const previewParts = computed(() => {
  const text = preview.value?.result || "";
  const entities = preview.value?.entities || [];
  const boundaries = [
    ...new Set([
      0,
      text.length,
      ...entities.flatMap((e: any) => [e.offset, e.offset + e.length])
    ])
  ]
    .filter((n: number) => n >= 0 && n <= text.length)
    .sort((a: number, b: number) => a - b);
  return boundaries.slice(0, -1).map((start: number, index: number) => {
    const end = boundaries[index + 1];
    const active = entities.filter(
      (e: any) => e.offset <= start && e.offset + e.length >= end
    );
    const kinds = active.map((e: any) => e.kind);
    const url =
      active.find((e: any) => e.kind === "MessageEntityTextUrl")?.data?.url ||
      "";
    return {
      text: text.slice(start, end),
      href: /^(?:https?:\/\/|tg:\/\/)/i.test(url) ? url : "",
      style: {
        fontWeight: kinds.includes("MessageEntityBold") ? "700" : undefined,
        fontStyle: kinds.includes("MessageEntityItalic") ? "italic" : undefined,
        textDecoration: kinds.includes("MessageEntityUnderline")
          ? "underline"
          : kinds.includes("MessageEntityStrike")
            ? "line-through"
            : undefined,
        fontFamily: kinds.some((k: string) =>
          ["MessageEntityCode", "MessageEntityPre"].includes(k)
        )
          ? "monospace"
          : undefined
      }
    };
  });
});
let generation = 0;
async function load() {
  if (interacting.value || fetching.value || !canLeave()) return;
  await read();
}
async function discard() {
  if (interacting.value || fetching.value) return;
  const taskId = id.value;
  const current = generation;
  confirming.value = true;
  try {
    await ElMessageBox.confirm(
      "放弃当前未保存的内容设置，重新读取已保存的内容？",
      "放弃修改",
      { type: "warning" }
    );
    if (
      current !== generation ||
      taskId !== id.value ||
      busy.value ||
      fetching.value
    )
      return;
    restoreSaved(saved => {
      Object.assign(form, saved.form);
      words.value = saved.words;
    });
    preview.value = undefined;
    confirming.value = false;
    await read();
  } catch (error) {
    if (current === generation && error !== "cancel" && error !== "close")
      notifyError(error);
  } finally {
    confirming.value = false;
  }
}
async function read() {
  const current = ++generation;
  preview.value = undefined;
  if (!id.value) {
    fetching.value = false;
    return;
  }
  fetching.value = true;
  try {
    const result = await request(`tasks/${id.value}/content`);
    if (current !== generation) return;
    Object.assign(form, result.settings);
    words.value = "";
    loaded.value = true;
    markSaved();
  } catch (error) {
    if (current === generation) notifyError(error);
  } finally {
    if (current === generation) fetching.value = false;
  }
}
watch(
  id,
  () => {
    loaded.value = false;
    words.value = "";
    sample.value = "";
    preview.value = undefined;
    markSaved();
    void read();
  },
  { immediate: true }
);
onUnmounted(() => generation++);
async function save() {
  if (!loaded.value || interacting.value || fetching.value || !id.value) return;
  if (
    scene.value === "filter" &&
    words.value.trim() &&
    form.filter_mode !== "off"
  )
    addWords();
  if (
    scene.value === "lines" &&
    form.line_rules.some(rule => !rule.pattern?.trim())
  )
    return ElMessage.warning("删行规则的匹配词不能为空，请填写或删除空行。");
  const taskId = id.value;
  busy.value = true;
  try {
    const result = await request(
      `tasks/${taskId}/content`,
      settingsPayload(true)
    );
    if (id.value === taskId) {
      Object.assign(form, result.settings);
      markSaved();
    }
    ElMessage.success(`任务 #${taskId} 的内容设置已保存`);
  } catch (error) {
    notifyError(error);
  } finally {
    busy.value = false;
  }
}
function addWords() {
  if (!loaded.value || interacting.value || fetching.value || !id.value) return;
  const key =
    form.filter_mode === "trigger" ? "trigger_words" : "blocked_words";
  form[key] = [
    ...new Set([
      ...form[key],
      ...words.value
        .split(/\r?\n/)
        .map(s => s.trim())
        .filter(Boolean)
    ])
  ];
  words.value = "";
}
function removeWord(index: number) {
  if (!loaded.value || interacting.value || fetching.value || !id.value) return;
  const key =
    form.filter_mode === "trigger" ? "trigger_words" : "blocked_words";
  form[key].splice(index, 1);
}
async function removeSuffix() {
  const taskId = id.value;
  if (!taskId || !loaded.value || interacting.value || fetching.value) return;
  const current = generation;
  confirming.value = true;
  try {
    await ElMessageBox.confirm(
      "删除当前任务的后缀文案？其他任务保持原样。",
      "删除后缀",
      { type: "warning" }
    );
    if (
      current !== generation ||
      id.value !== taskId ||
      !loaded.value ||
      busy.value ||
      fetching.value
    )
      return;
    form.suffix_text = "";
    form.suffix_entities = [];
    form.suffix_enabled = false;
    confirming.value = false;
    await save();
  } catch (error) {
    if (current === generation && error !== "cancel" && error !== "close")
      notifyError(error);
  } finally {
    confirming.value = false;
  }
}
async function formatSuffix(kind: string) {
  if (
    !id.value ||
    !loaded.value ||
    interacting.value ||
    fetching.value ||
    htmlSuffix.value
  )
    return;
  const taskId = id.value;
  const current = generation;
  const text = form.suffix_text;
  const input = suffixInput.value?.textarea as HTMLTextAreaElement | undefined;
  if (!input || input.selectionEnd <= input.selectionStart)
    return ElMessage.info("请先选中后缀里需要设置格式的文字");
  const offset = input.selectionStart,
    length = input.selectionEnd - offset;
  let url = "";
  if (kind === "MessageEntityTextUrl") {
    confirming.value = true;
    try {
      const result = await ElMessageBox.prompt(
        "输入所选文字的跳转地址",
        "设置超链接",
        {
          inputPlaceholder: "https://example.com",
          inputValidator: value =>
            /^https?:\/\/\S+$/i.test(value || "") ||
            "请填写以 http:// 或 https:// 开头的地址"
        }
      );
      url = result.value;
    } catch {
      return;
    } finally {
      confirming.value = false;
    }
  }
  if (
    current !== generation ||
    taskId !== id.value ||
    text !== form.suffix_text ||
    !loaded.value ||
    busy.value ||
    fetching.value
  )
    return;
  form.suffix_entities.push({ kind, offset, length, data: url ? { url } : {} });
}
function changedSuffix() {
  form.suffix_entities = [];
  preview.value = undefined;
}
async function runPreview() {
  if (!id.value || !loaded.value || interacting.value || fetching.value) return;
  if (!sample.value.trim()) return ElMessage.info("请先输入来源样文");
  const taskId = id.value;
  busy.value = true;
  try {
    const result = await request(`tasks/${taskId}/content/preview`, {
      text: sample.value,
      settings: settingsPayload()
    });
    if (taskId === id.value) preview.value = result;
  } catch (error) {
    notifyError(error);
  } finally {
    busy.value = false;
  }
}
</script>
<template>
  <el-card shadow="never">
    <template #header
      ><span class="font-semibold">{{ titles[scene] }}</span></template
    >
    <TaskPicker
      v-model="id"
      :tasks="tasks"
      :failed="failed"
      @retry="refreshTasks"
      :loading="loading"
      :dirty="dirty"
      :busy="interacting"
      @refresh="load"
      @discard="discard"
    />
    <el-skeleton v-if="id && loading && !loaded" :rows="7" :animated="false" />
    <div v-if="id && loaded">
      <el-alert
        class="mb-5"
        :closable="false"
        type="info"
        :title="`设置仅作用于任务 #${id}，其他绑定独立管理。`"
      />
      <el-form
        label-position="top"
        :disabled="interacting || loading"
        @submit.prevent="save"
      >
        <template v-if="scene === 'filter'">
          <el-form-item label="过滤模式"
            ><el-radio-group v-model="form.filter_mode"
              ><el-radio-button value="off">不过滤</el-radio-button
              ><el-radio-button value="block">屏蔽词模式</el-radio-button
              ><el-radio-button value="trigger"
                >触发词模式</el-radio-button
              ></el-radio-group
            ></el-form-item
          >
          <p class="text-sm text-gray-500 mb-4">
            屏蔽词命中任意一项就跳过整帖；触发词命中任意一项才搬运。两种模式互斥，切换时保留各自词表。
          </p>
          <el-form-item label="匹配设置"
            ><el-switch
              v-model="form.ignore_case"
              active-text="忽略英文字母大小写"
          /></el-form-item>
          <template v-if="form.filter_mode !== 'off'">
            <el-form-item label="添加词语（每行一个）"
              ><el-input
                v-model="words"
                type="textarea"
                :rows="4"
                maxlength="10000"
                placeholder="输入需要匹配的词语"
            /></el-form-item>
            <el-button class="mb-4" @click="addWords">添加到词表</el-button>
            <div class="flex flex-wrap gap-2 mb-5">
              <el-tag
                v-for="(word, index) in form.filter_mode === 'trigger'
                  ? form.trigger_words
                  : form.blocked_words"
                :key="word"
                :closable="!interacting && !loading"
                @close="removeWord(index)"
                >{{ word }}</el-tag
              >
            </div>
            <el-empty
              v-if="
                !(
                  form.filter_mode === 'trigger'
                    ? form.trigger_words
                    : form.blocked_words
                ).length
              "
              description="还没有添加词语"
              :image-size="60"
            />
          </template>
        </template>
        <template v-if="scene === 'links'">
          <el-form-item label="来源链接过滤"
            ><el-switch
              v-model="form.block_links"
              active-text="屏蔽带链接的来源帖子"
          /></el-form-item>
          <p class="text-sm text-gray-500 mb-5">
            检测来源文字中的外部网址和文字超链接，命中后整帖不搬运。Telegram
            频道、群组和个人链接保留；自己的后缀链接不受影响。
          </p>
        </template>
        <template v-if="scene === 'mentions'">
          <el-form-item label="来源用户提及"
            ><el-switch
              v-model="form.remove_mentions"
              active-text="删除原帖里的 @用户名和用户提及"
          /></el-form-item>
          <p class="text-sm text-gray-500 mb-5">
            只删除来源正文及媒体说明中的用户提及，其余内容和格式保留。邮箱、网址中的
            @ 和自己的后缀不受影响。
          </p>
        </template>
        <template v-if="scene === 'lines'">
          <p class="text-sm text-gray-500 mb-4">
            包含指定词语的整行会被替换。替换内容留空时删除该行，其他行保留；规则按列表顺序执行。
          </p>
          <el-table :data="form.line_rules" class="mb-4"
            ><el-table-column label="这一行包含" min-width="190"
              ><template #default="{ row }"
                ><el-input
                  v-model="row.pattern"
                  maxlength="500"
                  placeholder="需要匹配的词句" /></template></el-table-column
            ><el-table-column label="整行替换为" min-width="240"
              ><template #default="{ row }"
                ><el-input
                  v-model="row.replacement"
                  maxlength="4000"
                  placeholder="留空删除整行" /></template></el-table-column
            ><el-table-column label="启用" width="80"
              ><template #default="{ row }"
                ><el-switch v-model="row.enabled" /></template></el-table-column
            ><el-table-column label="操作" width="80"
              ><template #default="{ $index }"
                ><el-button
                  link
                  type="danger"
                  @click="form.line_rules.splice($index, 1)"
                  >删除</el-button
                ></template
              ></el-table-column
            ></el-table
          >
          <el-button
            class="mb-5"
            :disabled="form.line_rules.length >= 100"
            @click="
              form.line_rules.push({
                pattern: '',
                replacement: '',
                enabled: true
              })
            "
            >新增删行规则</el-button
          >
        </template>
        <template v-if="scene === 'suffix'">
          <el-form-item label="后缀开关"
            ><el-switch
              v-model="form.suffix_enabled"
              active-text="追加后缀文案"
          /></el-form-item>
          <el-form-item label="后缀内容"
            ><el-input
              ref="suffixInput"
              v-model="form.suffix_text"
              type="textarea"
              :rows="8"
              maxlength="16000"
              placeholder='填写文案，或粘贴 HTML：<b><a href="https://example.com">欢迎关注</a></b>'
              @input="changedSuffix"
          /></el-form-item>
          <div class="flex flex-wrap gap-2 mb-4">
            <el-button
              @mousedown.prevent
              :disabled="htmlSuffix"
              @click="formatSuffix('MessageEntityBold')"
              >加粗选中文字</el-button
            ><el-button
              @mousedown.prevent
              :disabled="htmlSuffix"
              @click="formatSuffix('MessageEntityItalic')"
              >斜体选中文字</el-button
            ><el-button
              @mousedown.prevent
              :disabled="htmlSuffix"
              @click="formatSuffix('MessageEntityTextUrl')"
              >添加超链接</el-button
            ><el-button
              type="danger"
              plain
              :loading="busy"
              @click="removeSuffix"
              >删除后缀文案</el-button
            >
          </div>
          <p class="text-sm text-gray-500 mb-4">
            相册只追加一次。支持普通文字、带格式文案及 Telegram
            HTML。编辑普通文字会清除本段格式，请完成文字后再设置加粗或链接。
          </p>
          <el-alert
            v-if="htmlSuffix"
            class="mb-4"
            type="info"
            :closable="false"
            title="已识别 HTML；预览和保存时会转换为文字格式。保存后显示解析后的文案，可用上方按钮调整格式。"
          />
          <el-table
            v-if="form.suffix_entities.length"
            :data="form.suffix_entities"
            class="mb-5"
            ><el-table-column label="文字" min-width="180"
              ><template #default="{ row }">{{
                form.suffix_text.slice(row.offset, row.offset + row.length)
              }}</template></el-table-column
            ><el-table-column label="格式" width="110"
              ><template #default="{ row }">{{
                (
                  {
                    MessageEntityBold: "加粗",
                    MessageEntityItalic: "斜体",
                    MessageEntityTextUrl: "超链接",
                    MessageEntityCustomEmoji: "自定义表情"
                  } as any
                )[row.kind] || "文字格式"
              }}</template></el-table-column
            ><el-table-column label="地址" min-width="200"
              ><template #default="{ row }">{{
                row.data?.url || "—"
              }}</template></el-table-column
            ><el-table-column width="80" label="操作"
              ><template #default="{ $index }"
                ><el-button
                  link
                  type="danger"
                  @click="form.suffix_entities.splice($index, 1)"
                  >移除</el-button
                ></template
              ></el-table-column
            ></el-table
          >
        </template>
        <el-button
          type="primary"
          :loading="busy"
          :disabled="!dirty || loading"
          @click="save"
          >保存当前任务设置</el-button
        >
      </el-form>
      <el-divider />
      <h3 class="font-semibold mb-3">试运行预览</h3>
      <p class="text-sm text-gray-500 mb-3">
        使用当前草稿测试过滤、删行、换词、删除用户提及和后缀，不保存，也不发送。
      </p>
      <el-input
        v-model="sample"
        type="textarea"
        :rows="4"
        maxlength="8192"
        placeholder="粘贴一段来源帖子的文字"
      />
      <el-button class="mt-3" :loading="busy" @click="runPreview"
        >查看处理结果</el-button
      >
      <div v-if="preview" class="mt-4">
        <el-alert
          :closable="false"
          :type="preview.filtered ? 'warning' : 'success'"
          :title="
            preview.filtered
              ? `该帖子将被跳过：${preview.reason}`
              : '该帖子可以搬运'
          "
        />
        <div
          v-if="!preview.filtered"
          class="mt-3 whitespace-pre-wrap break-words"
        >
          <template v-for="(part, index) in previewParts" :key="index"
            ><a
              v-if="part.href"
              :href="part.href"
              :style="part.style"
              class="text-primary underline"
              target="_blank"
              rel="noopener noreferrer"
              >{{ part.text }}</a
            ><span v-else :style="part.style">{{ part.text }}</span></template
          ><span v-if="!preview.result">（没有文字）</span>
        </div>
      </div>
    </div>
  </el-card>
</template>
