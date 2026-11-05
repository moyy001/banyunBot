<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import { request, notifyError, type Task } from "@/api/relay";
import { useOverview } from "./useOverview";
import TaskCreate from "./TaskCreate.vue";
import { taskStatusLabel, taskStatusType } from "./taskView";
import { useDraftGuard } from "./useDraftGuard";

defineOptions({ name: "RelayChannels" });
interface ChannelEntry {
  id: number;
  kind: "source" | "receiver";
  chat_id: number;
  title: string;
  username: string | null;
  binding_count: number;
  binding_ids: number[];
}
interface CatalogResponse {
  items: ChannelEntry[];
  has_more: boolean;
  account_ready: boolean;
}
interface ChannelPermissions {
  title: string;
  kind: "source" | "receiver";
  readable: boolean;
  can_send_messages: boolean;
  can_send_media: boolean;
  passed: boolean;
  message: string;
}
const route = useRoute(),
  router = useRouter();
const { data, loading, refresh } = useOverview();
const receiver = computed(() => route.path.includes("receivers"));
const kind = computed<"source" | "receiver">(() =>
  receiver.value ? "receiver" : "source"
);
const heading = computed(() => (receiver.value ? "接收频道" : "来源频道"));
const search = ref("");
const taskSearch = ref("");
const catalogItems = ref<ChannelEntry[]>([]);
const catalogLoading = ref(false);
const accountReady = ref<boolean>();
const createdBinding = ref<{ id: number; source: string; receiver: string }>();
const permissionsDialog = ref(false);
const permissions = ref<ChannelPermissions>();
const permissionEntry = ref<ChannelEntry>();
const checkBusy = ref<number>();
const selected = ref<ChannelEntry>();
const offset = ref(0),
  hasMore = ref(false);
const pageSize = 20;
const taskBusy = ref<number>();
const channelBusy = ref<number>();
const addDialog = ref(false),
  addBusy = ref(false),
  channelReference = ref("");
const bindingDialog = ref(false),
  bindBusy = ref(false);
const sourceOptions = ref<ChannelEntry[]>([]),
  receiverOptions = ref<ChannelEntry[]>([]);
const sourceLoading = ref(false),
  receiverLoading = ref(false);
const sourceId = ref<number>(),
  receiverId = ref<number>();
const bindingMode = ref("live_only"),
  startLink = ref("");
let generation = 0;
let permissionGeneration = 0;
let active = true;
const optionGeneration = { source: 0, receiver: 0 };
let poll: ReturnType<typeof setInterval> | undefined;
let searchTimer: ReturnType<typeof setTimeout> | undefined;
const tasks = computed(() =>
  (data.value?.tasks || []).filter(
    task =>
      (!selected.value || selected.value.binding_ids.includes(task.id)) &&
      `${task.source} ${task.target} ${task.id}`
        .toLowerCase()
        .includes(taskSearch.value.toLowerCase())
  )
);

async function loadCatalog(silent = false) {
  const version = ++generation;
  const query = new URLSearchParams({
    kind: kind.value,
    offset: String(offset.value),
    limit: String(pageSize),
    search: search.value
  });
  if (!silent) catalogLoading.value = true;
  try {
    const response = await request<CatalogResponse>(
      `channels/catalog?${query}`
    );
    if (version !== generation) return;
    catalogItems.value = response.items;
    accountReady.value = response.account_ready;
    hasMore.value = response.has_more;
    const current = response.items.find(item => item.id === selected.value?.id);
    if (current) selected.value = current;
  } catch (error) {
    if (version === generation && !silent) notifyError(error);
  } finally {
    if (version === generation) catalogLoading.value = false;
  }
}
async function refreshAll() {
  await Promise.all([loadCatalog(), refresh()]);
}
function page(delta: number) {
  offset.value = Math.max(0, offset.value + delta * pageSize);
  selected.value = undefined;
  loadCatalog();
}
function openAdd() {
  if (addDialog.value)
    return ElMessage.info("频道填写已保留，请继续填写或手动取消。");
  channelReference.value = "";
  addDialog.value = true;
}
async function checkPermissions(entry: ChannelEntry) {
  if (!active) return;
  const id = entry.id;
  const version = ++permissionGeneration;
  checkBusy.value = id;
  try {
    const result = await request<{ permissions: ChannelPermissions }>(
      `channels/catalog/${id}/check`,
      {}
    );
    if (version !== permissionGeneration) return;
    permissionEntry.value = entry;
    permissions.value = result.permissions;
    permissionsDialog.value = true;
  } catch (error) {
    if (version === permissionGeneration) notifyError(error);
  } finally {
    if (version === permissionGeneration) checkBusy.value = undefined;
  }
}
function continueBinding() {
  const entry = permissionEntry.value;
  if (!entry || checkBusy.value !== undefined || !permissions.value?.passed)
    return;
  permissionsDialog.value = false;
  openBinding(entry);
}
useDraftGuard(
  () =>
    addDialog.value
      ? { channelReference: channelReference.value }
      : bindingDialog.value
        ? {
            sourceId: sourceId.value,
            receiverId: receiverId.value,
            bindingMode: bindingMode.value,
            startLink: startLink.value
          }
        : undefined,
  () =>
    addBusy.value ||
    bindBusy.value ||
    taskBusy.value !== undefined ||
    channelBusy.value !== undefined
);
function cancelAdd() {
  channelReference.value = "";
  addDialog.value = false;
}
function cancelBinding() {
  sourceId.value = receiverId.value = undefined;
  startLink.value = "";
  bindingDialog.value = false;
}
async function addChannel() {
  if (addBusy.value) return;
  if (!channelReference.value.trim())
    return ElMessage.warning("请填写频道用户名、链接或 ID");
  const submittedKind = kind.value;
  addBusy.value = true;
  try {
    const result = await request<{ item: ChannelEntry }>("channels/catalog", {
      kind: submittedKind,
      ref: channelReference.value.trim()
    });
    ElMessage.success("频道已加入并登记，Bot 和网页都可选择");
    addDialog.value = false;
    if (kind.value === submittedKind) {
      search.value = "";
      offset.value = 0;
      await loadCatalog();
      if (result.item) await checkPermissions(result.item);
    }
  } catch (error) {
    notifyError(error);
  } finally {
    addBusy.value = false;
  }
}
async function removeChannel(entry: ChannelEntry) {
  if (channelBusy.value !== undefined) return;
  const id = entry.id;
  channelBusy.value = id;
  try {
    await ElMessageBox.confirm(
      `从目录移除「${entry.title}」？Telegram 频道、账号加入状态和已发布帖子保留。`,
      "移除频道",
      { type: "warning" }
    );
    await request(`channels/catalog/${id}/delete`, {});
    if (selected.value?.id === id) selected.value = undefined;
    ElMessage.success("已移除频道目录项");
    await loadCatalog();
  } catch (error) {
    if (error !== "cancel" && error !== "close") notifyError(error);
  } finally {
    channelBusy.value = undefined;
  }
}
async function loadOptions(type: "source" | "receiver", query = "") {
  const version = ++optionGeneration[type];
  const target = type === "source" ? sourceOptions : receiverOptions;
  const pending = type === "source" ? sourceLoading : receiverLoading;
  const chosen = type === "source" ? sourceId.value : receiverId.value;
  const previous = target.value.find(item => item.id === chosen);
  pending.value = true;
  try {
    const params = new URLSearchParams({
      kind: type,
      limit: "100",
      search: query
    });
    const response = await request<CatalogResponse>(
      `channels/catalog?${params}`
    );
    if (version !== optionGeneration[type]) return;
    target.value = response.items;
    if (previous && !target.value.some(item => item.id === previous.id))
      target.value.unshift(previous);
  } catch (error) {
    if (version === optionGeneration[type]) notifyError(error);
  } finally {
    if (version === optionGeneration[type]) pending.value = false;
  }
}
async function openBinding(entry?: ChannelEntry) {
  if (bindingDialog.value)
    return ElMessage.info("绑定填写已保留，请继续填写或手动取消。");
  sourceId.value = entry?.kind === "source" ? entry.id : undefined;
  receiverId.value = entry?.kind === "receiver" ? entry.id : undefined;
  sourceOptions.value = entry?.kind === "source" ? [entry] : [];
  receiverOptions.value = entry?.kind === "receiver" ? [entry] : [];
  bindingMode.value = "live_only";
  startLink.value = "";
  bindingDialog.value = true;
  await Promise.all([loadOptions("source"), loadOptions("receiver")]);
}
async function createBinding() {
  if (bindBusy.value) return;
  if (!sourceId.value || !receiverId.value)
    return ElMessage.warning("请选择一个来源频道和一个接收频道");
  if (bindingMode.value === "history_and_live" && !startLink.value.trim())
    return ElMessage.warning("请填写来源频道的历史起始帖子链接");
  bindBusy.value = true;
  try {
    const result = await request<{ task_id: number }>("channels/bindings", {
      source_id: sourceId.value,
      receiver_id: receiverId.value,
      start_link:
        bindingMode.value === "history_and_live" ? startLink.value.trim() : ""
    });
    if (!Number.isSafeInteger(result.task_id) || result.task_id <= 0)
      throw new Error(
        "服务未返回有效绑定编号，创建结果未确认，请刷新任务列表核对"
      );
    ElMessage.success(
      `独立绑定 #${result.task_id} 已创建并暂停；检查配置后点击开始`
    );
    createdBinding.value = {
      id: result.task_id,
      source:
        sourceOptions.value.find(entry => entry.id === sourceId.value)?.title ||
        "来源频道",
      receiver:
        receiverOptions.value.find(entry => entry.id === receiverId.value)
          ?.title || "接收频道"
    };
    bindingDialog.value = false;
    await refreshAll();
  } catch (error) {
    notifyError(error);
  } finally {
    bindBusy.value = false;
  }
}
async function action(task: Task, action: string) {
  if (taskBusy.value !== undefined) return;
  const id = task.id,
    paused = task.paused;
  taskBusy.value = id;
  try {
    if (action === "delete")
      await ElMessageBox.confirm(
        `删除任务 #${id} 的绑定、配置与记录？频道目录、Telegram 频道和已经发布的帖子保留。`,
        "删除绑定",
        { type: "warning" }
      );
    await request(
      action === "delete"
        ? `management/tasks/${id}/delete`
        : `tasks/${id}/${paused ? "resume" : "pause"}`,
      {}
    );
    ElMessage.success(action === "delete" ? "绑定已删除" : "绑定状态已更新");
    await refreshAll();
  } catch (error) {
    if (error !== "cancel" && error !== "close") notifyError(error);
  } finally {
    taskBusy.value = undefined;
  }
}

watch(kind, () => {
  generation++;
  offset.value = 0;
  selected.value = undefined;
  search.value = "";
  catalogItems.value = [];
  addDialog.value = false;
  loadCatalog();
});
watch(search, () => {
  if (searchTimer) clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    offset.value = 0;
    selected.value = undefined;
    loadCatalog();
  }, 250);
});
onMounted(() => {
  loadCatalog();
  poll = setInterval(() => {
    if (!document.hidden && !addBusy.value && !bindBusy.value)
      loadCatalog(true);
  }, 15000);
});
onUnmounted(() => {
  active = false;
  generation++;
  permissionGeneration++;
  optionGeneration.source++;
  optionGeneration.receiver++;
  if (poll) clearInterval(poll);
  if (searchTimer) clearTimeout(searchTimer);
});
</script>

<template>
  <div class="flex flex-col gap-4">
    <el-card shadow="never">
      <template #header
        ><div class="flex flex-wrap justify-between items-center gap-3">
          <span class="font-semibold">{{ heading }}目录</span>
          <div class="flex gap-2">
            <el-button :disabled="accountReady !== true" @click="openAdd"
              >添加{{ heading }}</el-button
            ><el-button
              type="primary"
              :disabled="accountReady !== true"
              @click="openBinding()"
              >新建独立绑定</el-button
            >
          </div>
        </div></template
      >
      <el-alert
        type="info"
        :closable="false"
        class="mb-4"
        title="先登录搬运账号，再登记来源和接收频道，然后检查权限并建立独立绑定。Bot 与网页共用目录、规则和进度。"
      />
      <el-alert
        v-if="accountReady === false"
        type="warning"
        :closable="false"
        class="mb-4"
      >
        <template #title>尚未登录搬运账号，请先登录后再添加频道</template>
        <el-button link type="primary" @click="router.push('/accounts/index')"
          >前往搬运账号</el-button
        >
      </el-alert>
      <div class="flex flex-wrap gap-3 mb-4">
        <el-input
          v-model="search"
          clearable
          placeholder="搜索频道名称、@用户名或频道 ID"
          style="width: min(420px, 100%)"
        /><el-button :loading="catalogLoading || loading" @click="refreshAll"
          >刷新</el-button
        >
      </div>
      <el-table v-loading="catalogLoading" :data="catalogItems" stripe>
        <el-table-column label="频道名称" min-width="180" prop="title" />
        <el-table-column label="用户名 / 频道 ID" min-width="200"
          ><template #default="{ row }"
            ><div>
              {{
                row.username ? `@${row.username}` : "私有频道 / 未记录用户名"
              }}
            </div>
            <div class="text-xs text-[var(--el-text-color-secondary)]">
              {{ row.chat_id }}
            </div></template
          ></el-table-column
        >
        <el-table-column label="独立绑定" width="100"
          ><template #default="{ row }"
            ><el-tag :type="row.binding_count ? 'success' : 'info'"
              >{{ row.binding_count }} 条</el-tag
            ></template
          ></el-table-column
        >
        <el-table-column label="操作" width="350" fixed="right"
          ><template #default="{ row }"
            ><el-button
              link
              type="primary"
              :disabled="accountReady !== true"
              @click="openBinding(row)"
              >绑定</el-button
            ><el-button
              link
              type="primary"
              :disabled="!row.binding_count"
              @click="selected = row"
              >查看绑定</el-button
            ><el-button
              link
              type="primary"
              :disabled="accountReady !== true"
              :loading="checkBusy === row.id"
              @click="checkPermissions(row)"
              >检查权限</el-button
            ><el-tooltip
              :disabled="!row.binding_count"
              content="请先删除这个频道的所有独立绑定"
              ><span
                ><el-button
                  link
                  type="danger"
                  :disabled="row.binding_count > 0"
                  :loading="channelBusy === row.id"
                  @click="removeChannel(row)"
                  >移除目录</el-button
                ></span
              ></el-tooltip
            ></template
          ></el-table-column
        >
        <template #empty
          ><el-skeleton
            v-if="catalogLoading"
            :rows="3"
            :animated="false" /><el-empty
            v-else
            :image-size="70"
            :description="`暂无${heading}，点击添加${heading}登记 @用户名或频道链接`"
        /></template>
      </el-table>
      <div class="flex flex-wrap justify-end items-center gap-3 mt-4">
        <span class="text-sm text-[var(--el-text-color-secondary)]"
          >第 {{ Math.floor(offset / pageSize) + 1 }} 页 · 每页
          {{ pageSize }} 个频道</span
        ><el-button :disabled="offset === 0 || catalogLoading" @click="page(-1)"
          >上一页</el-button
        ><el-button :disabled="!hasMore || catalogLoading" @click="page(1)"
          >下一页</el-button
        >
      </div>
    </el-card>

    <el-card v-if="createdBinding" shadow="never">
      <el-result
        icon="success"
        :title="`绑定 #${createdBinding.id} 已创建并暂停`"
        :sub-title="`${createdBinding.source} → ${createdBinding.receiver}。下一步配置策略与内容规则，再从任务列表开始搬运。`"
      >
        <template #extra
          ><div class="flex flex-wrap justify-center gap-2">
            <el-button
              type="primary"
              @click="
                router.push({
                  path: '/tasks/settings',
                  query: { task: createdBinding.id }
                })
              "
              >设置模式与频率</el-button
            ><el-button
              @click="
                router.push({
                  path: '/content/text',
                  query: { task: createdBinding.id }
                })
              "
              >配置内容规则</el-button
            ><el-button
              @click="
                router.push({
                  path: '/tasks/index',
                  query: { task: createdBinding.id }
                })
              "
              >查看任务 / 开始</el-button
            >
          </div></template
        >
      </el-result>
    </el-card>
    <el-card shadow="never">
      <template #header
        ><div class="flex flex-wrap justify-between items-center gap-3">
          <span class="font-semibold">{{
            selected ? `「${selected.title}」的独立绑定` : "全部独立频道绑定"
          }}</span
          ><TaskCreate @created="refreshAll" /></div
      ></template>
      <div class="flex flex-wrap gap-3 mb-4">
        <el-input
          v-model="taskSearch"
          clearable
          placeholder="搜索来源、接收频道或任务 ID"
          style="width: min(420px, 100%)"
        /><el-button v-if="selected" @click="selected = undefined"
          >查看全部绑定</el-button
        >
      </div>
      <el-table v-loading="loading && !data" :data="tasks" stripe>
        <el-table-column label="任务" width="80"
          ><template #default="{ row }"
            >#{{ row.id }}</template
          ></el-table-column
        >
        <el-table-column label="来源频道" min-width="180" prop="source" />
        <el-table-column label="接收频道" min-width="180" prop="target" />
        <el-table-column label="状态" width="120"
          ><template #default="{ row }"
            ><el-tag :type="taskStatusType(row)">{{
              taskStatusLabel(row)
            }}</el-tag></template
          ></el-table-column
        >
        <el-table-column label="操作" width="260" fixed="right"
          ><template #default="{ row }"
            ><el-button
              link
              type="primary"
              @click="
                router.push({ path: '/content/text', query: { task: row.id } })
              "
              >换词</el-button
            ><el-button
              link
              type="primary"
              @click="
                router.push({
                  path: '/tasks/settings',
                  query: { task: row.id }
                })
              "
              >绑定详情</el-button
            ><el-button
              link
              :type="row.paused ? 'success' : 'warning'"
              :loading="taskBusy === row.id"
              :disabled="taskBusy !== undefined || row.status === 'completed'"
              @click="action(row, 'toggle')"
              >{{
                row.status === "completed"
                  ? "已完成"
                  : row.paused
                    ? "开始 / 继续"
                    : "暂停"
              }}</el-button
            ><el-button
              link
              type="danger"
              :disabled="taskBusy !== undefined"
              @click="action(row, 'delete')"
              >删除绑定</el-button
            ></template
          ></el-table-column
        >
        <template #empty
          ><el-skeleton
            v-if="loading && !data"
            :rows="3"
            :animated="false" /><el-empty
            v-else
            description="暂无独立绑定，登记频道后点击新建独立绑定"
            :image-size="70"
        /></template>
      </el-table>
    </el-card>

    <el-dialog
      v-model="permissionsDialog"
      title="频道权限检查"
      width="min(560px, 95vw)"
    >
      <template v-if="permissions">
        <el-alert
          :type="permissions.passed ? 'success' : 'warning'"
          :closable="false"
          :title="permissions.message"
          class="mb-4"
        />
        <el-descriptions :column="1" border>
          <el-descriptions-item label="频道">{{
            permissions.title
          }}</el-descriptions-item>
          <el-descriptions-item label="类型">{{
            permissions.kind === "source" ? "来源频道" : "接收频道"
          }}</el-descriptions-item>
          <el-descriptions-item label="读取帖子">{{
            permissions.readable ? "可读取" : "不可读取"
          }}</el-descriptions-item>
          <template v-if="permissions.kind === 'receiver'">
            <el-descriptions-item label="发送文字">{{
              permissions.can_send_messages ? "有权限" : "无权限"
            }}</el-descriptions-item>
            <el-descriptions-item label="发送媒体">{{
              permissions.can_send_media ? "有权限" : "无权限"
            }}</el-descriptions-item>
          </template>
        </el-descriptions>
      </template>
      <template #footer>
        <el-button @click="permissionsDialog = false">返回频道</el-button>
        <el-button
          v-if="permissionEntry"
          :loading="checkBusy === permissionEntry.id"
          @click="checkPermissions(permissionEntry)"
          >重新检查</el-button
        >
        <el-button
          v-if="permissions?.passed"
          type="primary"
          :disabled="checkBusy !== undefined"
          @click="continueBinding"
          >继续绑定频道</el-button
        >
        <el-button
          v-else
          type="primary"
          @click="
            permissionsDialog = false;
            router.push('/accounts/index');
          "
          >查看搬运账号</el-button
        >
      </template>
    </el-dialog>
    <el-dialog
      v-model="addDialog"
      :title="`添加${heading}`"
      width="min(560px, 95vw)"
      :close-on-click-modal="false"
      :show-close="false"
      :close-on-press-escape="false"
    >
      <el-alert
        class="mb-4"
        type="info"
        :closable="false"
        title="会使用已登录的搬运账号加入并读取该频道。需要审批时，请待管理员批准后重新添加。接收频道还需授予账号发帖和媒体权限。"
      />
      <el-form
        label-position="top"
        :disabled="addBusy"
        @submit.prevent="addChannel"
        ><el-form-item label="频道用户名、频道链接或频道 ID"
          ><el-input
            v-model="channelReference"
            maxlength="512"
            placeholder="@channel、https://t.me/channel、-100… 或邀请链接" /></el-form-item
      ></el-form>
      <template #footer
        ><el-button :disabled="addBusy" @click="cancelAdd">取消</el-button
        ><el-button type="primary" :loading="addBusy" @click="addChannel"
          >加入并登记</el-button
        ></template
      >
    </el-dialog>
    <el-dialog
      v-model="bindingDialog"
      title="新建独立来源 → 接收绑定"
      width="min(600px, 95vw)"
      :close-on-click-modal="false"
      :show-close="false"
      :close-on-press-escape="false"
    >
      <el-alert
        type="info"
        :closable="false"
        class="mb-4"
        title="一次只选择一个来源和一个接收频道。创建后先暂停，检查内容规则后再点击开始。其他绑定保留各自配置。"
      />
      <el-form
        label-position="top"
        :disabled="bindBusy"
        @submit.prevent="createBinding"
      >
        <el-form-item label="来源频道"
          ><el-select
            v-model="sourceId"
            filterable
            remote
            :remote-method="query => loadOptions('source', query)"
            :loading="sourceLoading"
            placeholder="选择已登记来源，或输入名称 / @用户名搜索"
            style="width: 100%"
            ><el-option
              v-for="entry in sourceOptions"
              :key="entry.id"
              :value="entry.id"
              :label="`${entry.title} (${entry.username ? '@' + entry.username : entry.chat_id})`" /></el-select
        ></el-form-item>
        <el-form-item label="接收频道"
          ><el-select
            v-model="receiverId"
            filterable
            remote
            :remote-method="query => loadOptions('receiver', query)"
            :loading="receiverLoading"
            placeholder="选择已登记接收，或输入名称 / @用户名搜索"
            style="width: 100%"
            ><el-option
              v-for="entry in receiverOptions"
              :key="entry.id"
              :value="entry.id"
              :label="`${entry.title} (${entry.username ? '@' + entry.username : entry.chat_id})`" /></el-select
        ></el-form-item>
        <el-form-item label="搬运方式"
          ><el-radio-group v-model="bindingMode"
            ><el-radio value="live_only">只同步新帖子</el-radio
            ><el-radio value="history_and_live"
              >历史 + 实时</el-radio
            ></el-radio-group
          ></el-form-item
        >
        <el-form-item
          v-if="bindingMode === 'history_and_live'"
          label="历史起始帖子链接（属于选中的来源频道）"
          ><el-input
            v-model="startLink"
            maxlength="512"
            placeholder="https://t.me/频道/帖子ID"
        /></el-form-item>
      </el-form>
      <template #footer
        ><el-button :disabled="bindBusy" @click="cancelBinding">取消</el-button
        ><el-button type="primary" :loading="bindBusy" @click="createBinding"
          >创建并暂停</el-button
        ></template
      >
    </el-dialog>
  </div>
</template>
