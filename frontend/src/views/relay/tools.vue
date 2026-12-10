<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { request, dateText, notifyError } from "@/api/relay";
import { ElMessageBox } from "element-plus";
import { useTaskSelection } from "./useTaskSelection";
import { useDraftGuard } from "./useDraftGuard";
import TaskPicker from "./TaskPicker.vue";
defineOptions({ name: "RelayTools" });
const route = useRoute();
const tab = computed(() =>
  route.path.includes("preview")
    ? "preview"
    : route.path.includes("health")
      ? "health"
      : "setup"
);
const setup = ref<any>();
const health = ref<any>();
const busy = ref(false);
const setupOffset = ref(0),
  healthOffset = ref(0);
const preview = ref<any>();
const input = reactive({
  task_id: Number(route.query.task) || (undefined as number | undefined),
  input_mode: "manual",
  text: "",
  message_id: 1,
  rule_mode: "saved"
});
const rules = ref<any[]>([]);
const { dirty, markSaved, canLeave } = useDraftGuard(
  () =>
    tab.value === "preview"
      ? {
          text: input.text,
          input_mode: input.input_mode,
          message_id: input.message_id,
          rule_mode: input.rule_mode,
          rules: rules.value
        }
      : undefined,
  () => tab.value === "preview" && busy.value
);
const {
  tasks,
  id,
  failed,
  refreshTasks,
  loading: taskLoading
} = useTaskSelection({ canLeave: () => tab.value !== "preview" || canLeave() });
watch(
  id,
  value => {
    input.task_id = value;
    preview.value = undefined;
  },
  { immediate: true }
);
async function discardPreview() {
  if (busy.value) return;
  try {
    await ElMessageBox.confirm(
      "清空当前样文和试验规则？已保存的任务规则保持原样。",
      "放弃预览草稿"
    );
    Object.assign(input, {
      input_mode: "manual",
      text: "",
      message_id: 1,
      rule_mode: "saved"
    });
    rules.value = [];
    preview.value = undefined;
    markSaved();
  } catch (error) {
    if (error !== "cancel" && error !== "close") notifyError(error);
  }
}
const labels: Record<string, string> = {
  passed: "通过",
  failed: "未通过",
  warning: "需注意",
  unknown: "未确认",
  fresh: "正常",
  stale: "心跳过期",
  missing: "尚无心跳",
  waiting_account: "等待账号登录",
  reader_unavailable: "主读取账号不可用",
  degraded: "搬运服务未就绪",
  low: "余量不足",
  ok: "正常"
};
const type = (status: string) =>
  ["passed", "fresh", "ok"].includes(status)
    ? "success"
    : ["failed", "low"].includes(status)
      ? "danger"
      : "warning";
const size = (value: number) =>
  typeof value === "number" ? `${(value / 1024 ** 3).toFixed(1)} GB` : "未知";
async function check(force = false) {
  if (busy.value) return;
  busy.value = true;
  try {
    setup.value = await request(
      `operations/setup${force ? "/refresh" : ""}?offset=${setupOffset.value}&limit=20`,
      force ? {} : undefined
    );
  } catch (error) {
    notifyError(error);
  } finally {
    busy.value = false;
  }
}
async function checkHealth() {
  if (busy.value) return;
  busy.value = true;
  try {
    health.value = await request(
      `operations/health?offset=${healthOffset.value}&limit=20`
    );
  } catch (error) {
    notifyError(error);
  } finally {
    busy.value = false;
  }
}
async function page(direction: number) {
  if (tab.value === "setup") {
    setupOffset.value = Math.max(0, setupOffset.value + direction * 20);
    await check();
  } else {
    healthOffset.value = Math.max(0, healthOffset.value + direction * 20);
    await checkHealth();
  }
}
function addRule() {
  if (busy.value) return;
  if (rules.value.length < 20)
    rules.value.push({
      kind: "plain",
      pattern: "",
      replacement: "",
      ignore_case: true,
      enabled: true
    });
}
function removeRule(index: number) {
  if (!busy.value) rules.value.splice(index, 1);
}
async function runPreview() {
  if (busy.value) return;
  if (!input.task_id) return notifyError(new Error("请先选择搬运任务"));
  if (input.input_mode === "manual" && !input.text.trim())
    return notifyError(new Error("请填写要测试的文字"));
  busy.value = true;
  preview.value = undefined;
  try {
    preview.value = await request("operations/preview", {
      task_id: input.task_id,
      input_mode: input.input_mode,
      ...(input.input_mode === "source"
        ? { message_id: input.message_id }
        : { text: input.text }),
      ...(input.rule_mode === "candidate"
        ? {
            rules: rules.value.map((rule, index) => ({
              ...rule,
              priority: index
            }))
          }
        : {})
    });
    markSaved();
  } catch (error) {
    notifyError(error);
  } finally {
    busy.value = false;
  }
}
watch(tab, value => {
  if (value === "health") checkHealth();
  else if (value === "setup" && !setup.value) check();
});
watch(
  () => input.task_id,
  () => {
    preview.value = undefined;
  }
);
let timer: ReturnType<typeof setInterval>;
onMounted(() => {
  if (tab.value === "setup") check();
  else if (tab.value === "health") checkHealth();
  timer = setInterval(() => {
    if (tab.value === "health" && !busy.value && !document.hidden)
      checkHealth();
  }, 15000);
});
onUnmounted(() => clearInterval(timer));
</script>
<template>
  <el-card shadow="never">
    <template #header>{{
      tab === "preview"
        ? "文字替换预览"
        : tab === "health"
          ? "运行监控"
          : "配置检查"
    }}</template>
    <div>
      <section v-if="tab === 'setup'">
        <div class="flex flex-wrap gap-2 mb-4">
          <el-button type="primary" :loading="busy" @click="check()"
            >检查配置</el-button
          ><el-button :loading="busy" @click="check(true)"
            >重新检测频道权限</el-button
          ><el-button @click="$router.push('/accounts/index')"
            >账号中心</el-button
          >
        </div>
        <el-skeleton :loading="busy && !setup" :rows="8" :animated="false">
          <el-table :data="setup?.checks || []" stripe
            ><el-table-column
              prop="label"
              label="检查项目"
              min-width="160" /><el-table-column label="结果" width="120"
              ><template #default="{ row }"
                ><el-tag :type="type(row.status)">{{
                  labels[row.status] || row.status
                }}</el-tag></template
              ></el-table-column
            ><el-table-column prop="detail" label="检查说明" min-width="260"
          /></el-table>
          <h3 class="font-semibold mt-6 mb-3">任务权限与 Premium 条件</h3>
          <el-table :data="setup?.tasks || []"
            ><el-table-column label="任务" min-width="230"
              ><template #default="{ row }"
                >#{{ row.id }} {{ row.source }} → {{ row.target }}</template
              ></el-table-column
            ><el-table-column label="普通消息" width="120"
              ><template #default="{ row }"
                ><el-tag :type="type(row.status)">{{
                  labels[row.status] || row.status
                }}</el-tag></template
              ></el-table-column
            ><el-table-column label="合格 / Premium" width="150"
              ><template #default="{ row }"
                >{{ row.eligible_accounts ?? "—" }} /
                {{ row.premium_accounts ?? "—" }}</template
              ></el-table-column
            ><el-table-column label="自定义表情" width="130"
              ><template #default="{ row }"
                ><el-tag :type="type(row.premium_status)">{{
                  labels[row.premium_status] || row.premium_status
                }}</el-tag></template
              ></el-table-column
            ><el-table-column prop="detail" label="说明" min-width="230"
          /></el-table>
          <div class="flex items-center gap-3 mt-4">
            <el-button :disabled="!setupOffset || busy" @click="page(-1)"
              >上一页</el-button
            ><span class="text-sm text-gray-400"
              >共 {{ setup?.total_tasks ?? 0 }} 项 · 第
              {{ Math.floor(setupOffset / 20) + 1 }} 页</span
            ><el-button :disabled="!setup?.has_more || busy" @click="page(1)"
              >下一页</el-button
            >
          </div>
        </el-skeleton>
      </section>
      <section v-if="tab === 'health'">
        <div class="flex flex-wrap items-center gap-3 mb-4">
          <el-button type="primary" :loading="busy" @click="checkHealth"
            >刷新状态</el-button
          ><span class="text-sm text-gray-400"
            >最近更新 {{ dateText(health?.generated_at) }}</span
          >
        </div>
        <el-skeleton :loading="busy && !health" :rows="8" :animated="false">
          <el-row :gutter="16" class="mb-4"
            ><el-col
              v-for="metric in [
                { label: '待发批次', key: 'pending' },
                { label: '阻塞批次', key: 'blocked' },
                { label: '成功批次', key: 'successful' },
                { label: '按规则过滤', key: 'filtered' }
              ]"
              :key="metric.key"
              :xs="24"
              :sm="6"
              class="mb-2"
              ><el-statistic
                :title="metric.label"
                :value="health?.summary[metric.key] || 0" /></el-col
          ></el-row>
          <el-table :data="health?.tasks || []" stripe
            ><el-table-column label="任务" min-width="240"
              ><template #default="{ row }"
                >#{{ row.id }} {{ row.source }} → {{ row.target }}</template
              ></el-table-column
            ><el-table-column
              prop="label"
              label="状态"
              min-width="180"
            /><el-table-column label="待发 / 阻塞" width="130"
              ><template #default="{ row }"
                >{{ row.pending }} / {{ row.blocked }}</template
              ></el-table-column
            ><el-table-column label="等待时间" width="120"
              ><template #default="{ row }">{{
                row.wait_seconds ? `${row.wait_seconds} 秒` : "—"
              }}</template></el-table-column
            ><el-table-column label="最近成功" min-width="180"
              ><template #default="{ row }">{{
                dateText(row.last_success_at)
              }}</template></el-table-column
            ></el-table
          >
          <div class="flex items-center gap-3 mt-4">
            <el-button :disabled="!healthOffset || busy" @click="page(-1)"
              >上一页</el-button
            ><span class="text-sm text-gray-400"
              >共 {{ health?.total_tasks ?? 0 }} 项</span
            ><el-button :disabled="!health?.has_more || busy" @click="page(1)"
              >下一页</el-button
            >
          </div>
          <h3 class="font-semibold mt-6 mb-3">维护心跳与存储</h3>
          <template v-if="health?.resources">
            <h4 class="font-medium mb-2">搬运快照资源预算</h4>
            <el-descriptions :column="2" border class="mb-3">
              <el-descriptions-item label="容量台账">{{
                health.resources.usage.state === "ready"
                  ? "已建立"
                  : health.resources.usage.state === "unknown"
                    ? "尚未建立（首次保存媒体时建立）"
                    : "暂不可读取，请检查存储"
              }}</el-descriptions-item>
              <el-descriptions-item label="已保存 / 总上限"
                >{{ size(health.resources.usage.used_bytes) }} /
                {{
                  size(health.resources.limits.max_total_bytes)
                }}</el-descriptions-item
              >
              <el-descriptions-item label="正在预占">{{
                size(health.resources.usage.reserved_bytes)
              }}</el-descriptions-item>
              <el-descriptions-item label="单任务上限">{{
                size(health.resources.limits.max_task_bytes)
              }}</el-descriptions-item>
              <el-descriptions-item label="保留磁盘余量">{{
                size(health.resources.limits.min_free_disk_bytes)
              }}</el-descriptions-item>
              <el-descriptions-item label="同时下载上限"
                >{{
                  health.resources.limits.download_concurrency
                }}
                个</el-descriptions-item
              >
            </el-descriptions>
            <el-alert
              title="容量台账包含各任务原始快照和编辑衍生图；公共图片 API 缓存不计入此总量，但共享磁盘余量保护。手工增删文件后需重启服务，在下次媒体访问时重建台账。"
              type="info"
              :closable="false"
              class="mb-3"
            />
          </template>
          <el-alert
            :title="`维护心跳：${labels[health?.heartbeat.status] || '尚未检查'}`"
            :type="
              health?.heartbeat.status === 'fresh'
                ? 'success'
                : ['reader_unavailable', 'degraded'].includes(health?.heartbeat.status ?? '')
                  ? 'warning'
                  : 'info'
            "
            :closable="false"
            class="mb-3"
          />
          <el-table :data="health?.storage || []"
            ><el-table-column
              prop="path"
              label="存储位置"
              min-width="250"
            /><el-table-column label="可用 / 总容量" width="190"
              ><template #default="{ row }"
                >{{ size(row.free_bytes) }} /
                {{ size(row.total_bytes) }}</template
              ></el-table-column
            ><el-table-column label="状态" width="130"
              ><template #default="{ row }"
                ><el-tag :type="type(row.status)">{{
                  labels[row.status] || row.status
                }}</el-tag></template
              ></el-table-column
            ></el-table
          >
        </el-skeleton>
      </section>
      <section v-if="tab === 'preview'">
        <el-alert
          title="预览只读取内容，不发送帖子、不保存规则，也不改变任务进度。"
          type="info"
          :closable="false"
          class="mb-4"
        />
        <TaskPicker
          v-model="id"
          :tasks="tasks"
          :failed="failed"
          @retry="refreshTasks"
          :loading="taskLoading"
          :busy="busy"
          :dirty="dirty"
          hide-refresh
          @discard="discardPreview"
        />
        <el-form label-position="top" :disabled="busy || !id" @submit.prevent
          ><el-row :gutter="20"
            ><el-col :xs="24" :sm="12"
              ><el-form-item label="输入方式"
                ><el-select v-model="input.input_mode"
                  ><el-option value="manual" label="手动输入文字" /><el-option
                    value="source"
                    label="读取来源帖子（包含表情实体）" /></el-select></el-form-item></el-col
          ></el-row>
          <el-form-item v-if="input.input_mode === 'manual'" label="测试文字"
            ><el-input
              v-model="input.text"
              type="textarea"
              :rows="5"
              maxlength="8192"
              placeholder="粘贴要测试的文字" /></el-form-item
          ><el-form-item v-else label="来源消息 ID"
            ><el-input-number v-model="input.message_id" :min="1"
          /></el-form-item>
          <el-form-item label="规则来源"
            ><el-radio-group v-model="input.rule_mode"
              ><el-radio-button value="saved">任务已保存规则</el-radio-button
              ><el-radio-button value="candidate"
                >试验草稿规则</el-radio-button
              ></el-radio-group
            ></el-form-item
          >
          <div v-if="input.rule_mode === 'candidate'">
            <el-table :data="rules"
              ><el-table-column label="规则类型" width="145"
                ><template #default="{ row }"
                  ><el-select v-model="row.kind"
                    ><el-option value="plain" label="普通替换" /><el-option
                      value="regex"
                      label="正则替换" /></el-select></template></el-table-column
              ><el-table-column label="匹配内容" min-width="180"
                ><template #default="{ row }"
                  ><el-input
                    v-model="row.pattern"
                    maxlength="500" /></template></el-table-column
              ><el-table-column label="替换内容" min-width="180"
                ><template #default="{ row }"
                  ><el-input
                    v-model="row.replacement"
                    maxlength="4000" /></template></el-table-column
              ><el-table-column label="忽略大小写" width="110"
                ><template #default="{ row }"
                  ><el-switch
                    v-model="row.ignore_case" /></template></el-table-column
              ><el-table-column label="启用" width="80"
                ><template #default="{ row }"
                  ><el-switch
                    v-model="row.enabled" /></template></el-table-column
              ><el-table-column label="操作" width="80"
                ><template #default="{ $index }"
                  ><el-button
                    link
                    type="danger"
                    :disabled="busy"
                    @click="removeRule($index)"
                    >删除</el-button
                  ></template
                ></el-table-column
              ></el-table
            ><el-button
              class="my-3"
              :disabled="rules.length >= 20"
              @click="addRule"
              >添加规则（最多 20 条）</el-button
            >
          </div>
          <el-button
            type="primary"
            :loading="busy"
            :disabled="!input.task_id"
            @click="runPreview"
            >执行预览</el-button
          >
        </el-form>
        <div v-if="preview" class="mt-5">
          <el-alert
            :title="`${preview.rule_count} 条规则 · ${preview.changed ? '文字已变化' : '文字未变化'} · 自定义表情 ${preview.custom_emoji_count} 个 · ${preview.custom_emoji_preserved ? '表情实体保持' : '表情实体有差异'}`"
            type="success"
            :closable="false"
            class="mb-4"
          /><el-row :gutter="16"
            ><el-col :xs="24" :sm="12" class="mb-3"
              ><el-card shadow="never"
                ><template #header>原文</template>
                <pre class="whitespace-pre-wrap break-words">{{
                  preview.original || "（没有文字）"
                }}</pre>
              </el-card></el-col
            ><el-col :xs="24" :sm="12" class="mb-3"
              ><el-card shadow="never"
                ><template #header>替换后</template>
                <pre class="whitespace-pre-wrap break-words">{{
                  preview.result || "（没有文字）"
                }}</pre>
              </el-card></el-col
            ></el-row
          ><el-collapse
            ><el-collapse-item title="格式与自定义表情实体" name="entities"
              ><el-table
                :data="[
                  ...(preview.original_entities || []).map(entity => ({
                    ...entity,
                    version: '原文'
                  })),
                  ...(preview.result_entities || []).map(entity => ({
                    ...entity,
                    version: '结果'
                  }))
                ]"
                ><el-table-column prop="version" label="版本" /><el-table-column
                  prop="kind"
                  label="类型" /><el-table-column
                  prop="offset"
                  label="位置" /><el-table-column
                  prop="length"
                  label="长度" /><el-table-column
                  prop="document_id"
                  label="表情 ID" /></el-table></el-collapse-item
          ></el-collapse>
        </div>
      </section>
    </div>
  </el-card>
</template>
