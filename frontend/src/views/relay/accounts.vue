<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import {
  ElMessage,
  ElMessageBox,
  type FormInstance,
  type FormRules
} from "element-plus";
import { useRoute, useRouter } from "vue-router";
import { request, notifyError, dateText, RelayRequestError } from "@/api/relay";
import { useDraftGuard } from "./useDraftGuard";
defineOptions({ name: "RelayAccounts" });
const route = useRoute();
const router = useRouter();
const isAssignmentPage = computed(() => route.path.includes("assignments"));
const accounts = ref<any[]>([]);
interface Assignment {
  task_id: number;
  source: string;
  target: string;
  checked_at: string | null;
  stale: boolean;
  accounts: {
    label: string;
    eligible: boolean;
    premium: boolean | null;
    reason: string;
  }[];
}
const assignments = ref<Assignment[]>([]);
const page = ref(1);
const pageSize = 10;
const total = ref(0);
const checkingId = ref<number>();
let loadSequence = 0;
const rotation = ref(false);
const loading = ref(false);
const attempted = ref(false);
const operation = ref("");
const dialog = ref(false);
const detailsOpen = ref(false);
const selectedAccountId = ref<string>();
const deleting = ref(false);
const accountDetails = computed(() =>
  accounts.value.find(account => account.id === selectedAccountId.value)
);
function showDetails(account: any) {
  selectedAccountId.value = account.id;
  detailsOpen.value = true;
}
async function deleteAccount(account: any) {
  if (deleting.value) return;
  deleting.value = true;
  try {
    const plan = await request(`accounts/${account.id}/delete`, {
      confirm: false
    });
    const preview = plan.preview || plan;
    if (preview.allowed === false || preview.blocked)
      return ElMessage.warning(preview.reason || "请先处理此账号关联的任务");
    const names = (preview.tasks || preview.affected_tasks || [])
      .map(
        (task: any) =>
          `#${task.id || task.task_id} ${task.source || task.source_title || ""} → ${task.target || task.target_title || ""}`
      )
      .join("；");
    await ElMessageBox.confirm(
      `删除搬运账号“${account.label}”？${names ? `以下任务会先暂停：${names}。` : ""}绑定和已发布的帖子保留。`,
      "删除搬运账号",
      {
        type: "warning",
        confirmButtonText: "确认删除",
        cancelButtonText: "取消"
      }
    );
    await request(`accounts/${account.id}/delete`, { confirm: true });
    detailsOpen.value = false;
    ElMessage.success("账号已删除");
    await load();
  } catch (error) {
    if (error !== "cancel" && error !== "close") notifyError(error);
  } finally {
    deleting.value = false;
  }
}
const step = ref(0);
const submitting = ref(false);
const loginId = ref("");
const passwordRequired = ref(false);
const formRef = ref<FormInstance>();
const form = reactive({
  label: "",
  api_id: "",
  api_hash: "",
  phone: "",
  premium_expires_at: "",
  code: "",
  password: ""
});
const rules: FormRules = {
  label: [{ required: true, message: "请填写账号名称", trigger: "blur" }],
  api_id: [
    {
      required: true,
      pattern: /^[1-9][0-9]*$/,
      message: "请填写有效的数字 API ID",
      trigger: "blur"
    }
  ],
  api_hash: [
    {
      required: true,
      pattern: /^[a-fA-F0-9]{32}$/,
      message: "请填写 32 位 API Hash",
      trigger: "blur"
    }
  ],
  phone: [
    {
      required: true,
      pattern: /^\+[1-9][0-9]{6,14}$/,
      message: "手机号需包含国家区号，且不要有空格",
      trigger: "blur"
    }
  ]
};
const premiumCount = computed(
  () => accounts.value.filter(a => a.premium === true).length
);
const connectedCount = computed(
  () => accounts.value.filter(a => a.connected).length
);
const statuses: Record<string, string> = {
  online: "在线",
  restricted: "受限",
  frozen: "冻结",
  offline: "离线",
  disabled: "已停用",
  invalid_session: "登录失效",
  error: "检测失败"
};
const assignmentReasons: Record<string, string> = {
  source_unreadable: "来源频道不可读",
  target_messages_forbidden: "目标禁止发送消息",
  target_media_forbidden: "目标禁止发送媒体"
};
function reasonText(reason: string, eligible: boolean) {
  return reason
    ? reason
        .split(",")
        .map(value => assignmentReasons[value] || value)
        .join("；")
    : eligible
      ? "频道权限就绪"
      : "等待检测";
}
const limit = (value: boolean | null) =>
  value === true ? "受限" : value === false ? "正常" : "未知";
async function load() {
  if (!route.path.startsWith("/accounts/")) return;
  const sequence = ++loadSequence;
  const currentPage = page.value;
  loading.value = true;
  try {
    if (isAssignmentPage.value) {
      const data = await request<{
        assignments: Assignment[];
        total: number;
        rotation_enabled: boolean;
      }>(
        `accounts/assignments?offset=${(currentPage - 1) * pageSize}&limit=${pageSize}`
      );
      if (sequence !== loadSequence) return;
      total.value = data.total;
      const lastPage = Math.max(1, Math.ceil(data.total / pageSize));
      if (currentPage > lastPage) {
        page.value = lastPage;
        return;
      }
      assignments.value = data.assignments;
      rotation.value = data.rotation_enabled;
    } else {
      const data = await request("accounts");
      if (sequence !== loadSequence) return;
      accounts.value = data.accounts;
      rotation.value = data.rotation_enabled !== false;
    }
  } catch (error) {
    if (sequence === loadSequence) notifyError(error);
  } finally {
    if (sequence === loadSequence) {
      loading.value = false;
      attempted.value = true;
    }
  }
}
function add() {
  if (dialog.value || loginId.value) {
    dialog.value = true;
    ElMessage.info("登录进度已保留，请继续当前步骤，或点击取消登录");
    return;
  }
  Object.keys(form).forEach(key => (form[key] = ""));
  step.value = 0;
  loginId.value = "";
  passwordRequired.value = false;
  dialog.value = true;
}
useDraftGuard(
  () => (dialog.value ? "login" : undefined),
  () => deleting.value || Boolean(operation.value) || submitting.value
);
async function cancelLogin() {
  if (submitting.value) return;
  submitting.value = true;
  try {
    if (loginId.value)
      await request("accounts/login/cancel", { login_id: loginId.value });
    loginId.value = "";
    step.value = 0;
    passwordRequired.value = false;
    Object.keys(form).forEach(key => (form[key] = ""));
    dialog.value = false;
    ElMessage.info("已取消账号登录");
  } catch (error) {
    notifyError(error);
  } finally {
    submitting.value = false;
  }
}
async function sendCode() {
  if (submitting.value) return;
  submitting.value = true;
  try {
    if (!(await formRef.value?.validate().catch(() => false))) return;
    const data = await request("accounts/login/start", {
      ...form,
      api_id: Number(form.api_id)
    });
    loginId.value = data.login_id;
    step.value = 1;
    ElMessage.success("验证码已发送，请查看 Telegram");
  } catch (error) {
    notifyError(error);
  } finally {
    submitting.value = false;
  }
}
async function complete() {
  if (submitting.value) return;
  if (!passwordRequired.value && !form.code.trim()) {
    ElMessage.warning("请填写 Telegram 验证码");
    return;
  }
  if (passwordRequired.value && !form.password) {
    ElMessage.warning("请填写两步验证密码");
    return;
  }
  submitting.value = true;
  try {
    const data = await request("accounts/login/complete", {
      login_id: loginId.value,
      code: form.code.trim(),
      password: form.password
    });
    if (data.password_required) {
      passwordRequired.value = true;
      form.code = "";
      ElMessage.warning("此账号开启了两步验证，请填写密码");
      return;
    }
    loginId.value = "";
    passwordRequired.value = false;
    step.value = 0;
    dialog.value = false;
    form.code = form.password = form.api_hash = "";
    ElMessage.success("账号登录成功");
    await load();
  } catch (error) {
    if (
      error instanceof RelayRequestError &&
      [
        "code_expired",
        "login session expired",
        "account_already_exists"
      ].includes(error.code)
    ) {
      step.value = 0;
      loginId.value = "";
      passwordRequired.value = false;
      form.code = form.password = "";
    }
    notifyError(error);
  } finally {
    submitting.value = false;
  }
}
async function toggle(account: any) {
  if (operation.value || loading.value) return;
  operation.value = String(account.id);
  try {
    await request(`accounts/${encodeURIComponent(account.id)}/toggle`, {
      enabled: !account.enabled
    });
    await load();
  } catch (error) {
    notifyError(error);
  } finally {
    operation.value = "";
  }
}
async function toggleRotation() {
  if (operation.value || loading.value) return;
  operation.value = "rotation";
  try {
    await request("accounts/rotation", { enabled: !rotation.value });
    await load();
  } catch (error) {
    notifyError(error);
  } finally {
    operation.value = "";
  }
}
async function checkPermissions(taskId: number) {
  if (checkingId.value !== undefined || operation.value) return;
  checkingId.value = taskId;
  try {
    await request("accounts/assignments/refresh", { task_id: taskId });
    ElMessage.success(`任务 #${taskId} 权限检测完成`);
    if (isAssignmentPage.value) await load();
  } catch (error) {
    notifyError(error);
  } finally {
    checkingId.value = undefined;
  }
}
watch([() => route.path, page], () => {
  ++loadSequence;
  assignments.value = [];
  attempted.value = false;
  load();
});
let timer: ReturnType<typeof setInterval>;
onMounted(() => {
  load();
  timer = setInterval(() => {
    if (
      !document.hidden &&
      !dialog.value &&
      !loading.value &&
      checkingId.value === undefined
    )
      load();
  }, 15000);
});
onUnmounted(() => {
  ++loadSequence;
  clearInterval(timer);
});
</script>

<template>
  <div>
    <el-row v-if="!isAssignmentPage" :gutter="16"
      ><el-col
        v-for="stat in [
          { title: '已添加账号', value: accounts.length },
          { title: '已连接账号', value: connectedCount },
          { title: 'Premium 账号', value: premiumCount }
        ]"
        :key="stat.title"
        :xs="12"
        :lg="8"
        class="mb-4"
        ><el-card shadow="never"
          ><el-skeleton :loading="!attempted" :rows="1" :animated="false"
            ><el-statistic
              :title="stat.title"
              :value="stat.value" /></el-skeleton></el-card></el-col
    ></el-row>
    <el-card v-if="!isAssignmentPage" shadow="never" class="mb-4">
      <template #header
        ><div class="flex flex-wrap items-center justify-between gap-2">
          <span class="font-semibold">搬运账号</span>
          <div>
            <el-button :loading="loading" @click="load">刷新</el-button
            ><el-button type="primary" @click="add">添加账号</el-button>
          </div>
        </div></template
      >
      <el-alert
        title="搬运账号需要加入来源与目标频道，并拥有目标频道的发送权限。API ID、API Hash 用于用户账号登录。"
        type="info"
        :closable="false"
        class="mb-4"
      />
      <el-alert
        v-if="connectedCount"
        type="success"
        :closable="false"
        class="mb-4"
        title="账号已就绪。下一步添加来源和接收频道，再检查权限并建立绑定。"
      >
        <div class="flex flex-wrap gap-2 mt-2">
          <el-button
            size="small"
            type="primary"
            @click="router.push('/tasks/sources')"
            >添加来源频道</el-button
          ><el-button size="small" @click="router.push('/tasks/receivers')"
            >添加接收频道</el-button
          >
        </div>
      </el-alert>
      <el-table
        v-loading="loading && !attempted"
        :data="accounts"
        row-key="id"
        stripe
      >
        <el-table-column prop="label" label="账号名称" min-width="160"
          ><template #default="{ row }"
            >{{ row.label
            }}<el-tag v-if="row.reader" size="small" class="ml-2"
              >监听主号</el-tag
            >
            <div class="text-xs text-gray-400 mt-1">
              {{ row.phone_hint }}
            </div></template
          ></el-table-column
        >
        <el-table-column label="账号状态" width="130"
          ><template #default="{ row }"
            ><el-tag
              :type="
                row.connected ? 'success' : row.enabled ? 'danger' : 'info'
              "
              >{{ statuses[row.status] || row.status }}</el-tag
            >
            <div class="text-xs text-gray-400 mt-1">
              {{ row.connected ? "已连接" : "未连接" }}
            </div></template
          ></el-table-column
        >
        <el-table-column label="Premium" width="110"
          ><template #default="{ row }">{{
            row.premium === true
              ? "已开通"
              : row.premium === false
                ? "未开通"
                : "未知"
          }}</template></el-table-column
        >
        <el-table-column label="收取 / 发送" min-width="130"
          ><template #default="{ row }"
            >{{ limit(row.receive_restricted) }} /
            {{ limit(row.send_restricted) }}</template
          ></el-table-column
        >
        <el-table-column label="操作" width="140" fixed="right"
          ><template #default="{ row }"
            ><el-button link type="primary" @click="showDetails(row)"
              >详情</el-button
            ><el-button
              link
              type="primary"
              :disabled="
                row.reader || row.id === 'primary' || !!operation || loading
              "
              :loading="operation === String(row.id)"
              @click="toggle(row)"
              >{{ row.enabled ? "停用" : "启用" }}</el-button
            ></template
          ></el-table-column
        >
        <template #empty
          ><el-skeleton
            v-if="!attempted"
            :rows="3"
            :animated="false"
          /><el-empty v-else description="还没有搬运账号" :image-size="90"
            ><el-button type="primary" @click="add"
              >添加第一个账号</el-button
            ></el-empty
          ></template
        >
      </el-table>
    </el-card>
    <el-card v-if="isAssignmentPage" shadow="never" class="mb-4"
      ><template #header
        ><div class="flex flex-wrap items-center justify-between gap-3">
          <span>账号轮询与权限分配</span>
          <div class="flex flex-wrap items-center gap-3">
            <el-switch
              :model-value="rotation"
              :disabled="!!operation || loading"
              active-text="自动轮询"
              @change="toggleRotation"
            /><el-button :loading="loading" @click="load"
              >刷新缓存列表</el-button
            >
          </div>
        </div></template
      >
      <p class="text-gray-500 text-sm mb-3">
        此列表只读取缓存，不会查询 Telegram。展开任务可单独检测权限。
      </p>
      <el-collapse v-if="assignments.length"
        ><el-collapse-item
          v-for="task in assignments"
          :key="task.task_id"
          :name="task.task_id"
          :title="`#${task.task_id} ${task.source} → ${task.target} · ${task.checked_at ? (task.stale ? '缓存已过期' : '已缓存') : '尚未检测'}`"
          ><el-table v-if="task.checked_at" :data="task.accounts"
            ><el-table-column prop="label" label="账号" /><el-table-column
              label="分配状态"
              ><template #default="{ row }"
                ><el-tag :type="row.eligible ? 'success' : 'warning'">{{
                  row.eligible ? "可用" : "不可用"
                }}</el-tag></template
              ></el-table-column
            ><el-table-column label="Premium"
              ><template #default="{ row }">{{
                row.premium === true ? "是" : "否"
              }}</template></el-table-column
            ><el-table-column label="检测说明" min-width="200"
              ><template #default="{ row }">{{
                reasonText(row.reason, row.eligible)
              }}</template></el-table-column
            ></el-table
          >
          <p class="text-gray-400 text-sm mt-2">
            {{
              task.checked_at
                ? "最近检测 " + dateText(task.checked_at)
                : "尚无检测记录"
            }}
            <el-button
              link
              type="primary"
              :loading="checkingId === task.task_id"
              :disabled="
                checkingId !== undefined && checkingId !== task.task_id
              "
              @click="checkPermissions(task.task_id)"
              >检测此任务</el-button
            >
          </p></el-collapse-item
        ></el-collapse
      ><el-skeleton
        v-else-if="!attempted || loading"
        :rows="4"
        :animated="false"
      /><el-empty v-else description="暂无搬运任务" :image-size="65" />
      <el-pagination
        v-if="total > pageSize"
        v-model:current-page="page"
        :page-size="pageSize"
        :total="total"
        layout="prev, pager, next, total"
        class="mt-4"
      />
    </el-card>
    <el-collapse v-if="!isAssignmentPage"
      ><el-collapse-item title="账号使用说明" name="help"
        ><p>
          每个任务的账号都必须能读取来源频道，并能向目标频道发送文字与媒体。自定义表情只分配给符合权限要求的
          Premium 账号。冻结或受限账号请先在 Telegram 检查状态。
        </p></el-collapse-item
      ></el-collapse
    >
    <el-dialog
      v-model="detailsOpen"
      title="搬运账号详情"
      width="min(580px, 95vw)"
    >
      <el-descriptions v-if="accountDetails" :column="1" border>
        <el-descriptions-item label="账号名称">{{
          accountDetails.label
        }}</el-descriptions-item>
        <el-descriptions-item label="手机号">{{
          accountDetails.phone_hint
        }}</el-descriptions-item>
        <el-descriptions-item label="账号状态">{{
          statuses[accountDetails.status] || accountDetails.status
        }}</el-descriptions-item>
        <el-descriptions-item label="连接状态">{{
          accountDetails.connected ? "已连接" : "未连接"
        }}</el-descriptions-item>
        <el-descriptions-item label="用途">{{
          accountDetails.reader ? "来源监听主号" : "搬运发送账号"
        }}</el-descriptions-item>
        <el-descriptions-item label="Premium">{{
          accountDetails.premium === true
            ? "已开通"
            : accountDetails.premium === false
              ? "未开通"
              : "未知"
        }}</el-descriptions-item>
        <el-descriptions-item label="Premium 到期日">{{
          accountDetails.premium_expires_at || "未记录"
        }}</el-descriptions-item>
        <el-descriptions-item label="收取 / 发送"
          >{{ limit(accountDetails.receive_restricted) }} /
          {{ limit(accountDetails.send_restricted) }}</el-descriptions-item
        >
        <el-descriptions-item label="冻结状态">{{
          accountDetails.frozen === true
            ? "已冻结"
            : accountDetails.frozen === false
              ? "未冻结"
              : "未确认"
        }}</el-descriptions-item>
        <el-descriptions-item label="限制原因">{{
          accountDetails.restriction_reason || "无"
        }}</el-descriptions-item>
      </el-descriptions>
      <template #footer
        ><el-button @click="detailsOpen = false">关闭</el-button
        ><el-button
          v-if="accountDetails"
          type="danger"
          :loading="deleting"
          @click="deleteAccount(accountDetails)"
          >删除账号</el-button
        ></template
      >
    </el-dialog>
    <el-dialog
      v-model="dialog"
      title="添加搬运账号"
      width="min(560px, 94vw)"
      :close-on-click-modal="false"
      :close-on-press-escape="false"
      :show-close="false"
      destroy-on-close
    >
      <el-steps :active="step" finish-status="success" simple class="mb-5"
        ><el-step title="账号信息" /><el-step title="验证登录"
      /></el-steps>
      <el-form
        v-if="step === 0"
        ref="formRef"
        :model="form"
        :rules="rules"
        :disabled="submitting"
        label-position="top"
        @submit.prevent
      >
        <el-form-item label="账号名称" prop="label"
          ><el-input
            v-model="form.label"
            maxlength="80"
            placeholder="例如：主搬运账号"
        /></el-form-item>
        <el-row :gutter="16"
          ><el-col :span="10"
            ><el-form-item label="API ID" prop="api_id"
              ><el-input
                v-model.trim="form.api_id"
                inputmode="numeric"
                placeholder="数字 API ID" /></el-form-item></el-col
          ><el-col :span="14"
            ><el-form-item label="API Hash" prop="api_hash"
              ><el-input
                v-model.trim="form.api_hash"
                type="password"
                show-password
                maxlength="32"
                placeholder="32 位 API Hash" /></el-form-item></el-col
        ></el-row>
        <p class="text-sm text-gray-400 mb-4">
          尚未申请？在
          <a
            class="text-blue-500"
            href="https://my.telegram.org"
            target="_blank"
            rel="noopener"
            >my.telegram.org</a
          >
          的 API development tools 获取。
        </p>
        <el-form-item label="手机号（含国家区号）" prop="phone"
          ><el-input v-model.trim="form.phone" placeholder="+8613800000000"
        /></el-form-item>
        <el-form-item label="Premium 到期日（选填）"
          ><el-date-picker
            v-model="form.premium_expires_at"
            type="date"
            value-format="YYYY-MM-DD"
            placeholder="没有或不清楚可留空"
            style="width: 100%"
        /></el-form-item>
      </el-form>
      <el-form
        v-else
        :disabled="submitting"
        label-position="top"
        @submit.prevent
        ><el-alert
          :title="
            passwordRequired
              ? '请填写此账号的两步验证密码。'
              : '验证码通常发送到 Telegram 客户端，请查看服务通知。'
          "
          type="info"
          :closable="false"
          class="mb-4" /><el-form-item
          v-if="!passwordRequired"
          label="Telegram 验证码"
          ><el-input
            v-model="form.code"
            inputmode="numeric"
            autocomplete="one-time-code"
            placeholder="请输入验证码" /></el-form-item
        ><el-form-item label="两步验证密码（未设置可留空）"
          ><el-input
            v-model="form.password"
            type="password"
            show-password
            autocomplete="off" /></el-form-item
      ></el-form>
      <template #footer
        ><el-button :disabled="submitting" @click="cancelLogin"
          >取消登录</el-button
        ><el-button
          type="primary"
          :loading="submitting"
          @click="step === 0 ? sendCode() : complete()"
          >{{ step === 0 ? "发送验证码" : "完成登录" }}</el-button
        ></template
      >
    </el-dialog>
  </div>
</template>
